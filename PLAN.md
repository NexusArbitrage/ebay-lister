# eBay Listing & Inventory Manager — Phase 1 Architecture Plan

> **Status:** APPROVED — v1.1 (four owner adjustments applied)
> **Owner:** Lead Software Engineer · **Scope:** Phase 1 (local-first listing pipeline)
> **Phase 2:** schema-ready only — no Phase 2 code in Phase 1.
> **Gate:** No Step 1 application code is written until the owner confirms.

## Changelog

### v1.1 — approved adjustments
| # | Change |
|---|---|
| A1 | Default vision model is now **`gemini-3.5-flash-lite`** — applied in `.env.example` *and* in the `prompt_templates` / `app_settings` seed data (§6, §7 Step 4). |
| A2 | QR shooting order is **label FIRST**: the QR label photo is taken *before* that product's photos, and the run continues until the next QR label photo appears (§9, §11). |
| A3 | `storage_bin` is **optional** — removed from `approval_service` mandatory checks; it stays an editable field before *and* after approval/publishing (§4.4, §7 Step 5). |
| A4 | Former "Open Questions" replaced by **§10 Locked Configuration Decisions** (marketplace/currency, fixed-price + condition, policies, caches, label presets, SEO rules). |

---

## 0. Architectural Decisions & Assumptions

| # | Decision | Rationale |
|---|---|---|
| D1 | `backend/` and `frontend/` are two independent projects; no shared codegen in Phase 1. | Simple tooling; the API contract is this document + OpenAPI at `/docs`. |
| D2 | SQLite in **WAL mode**, `PRAGMA foreign_keys=ON`, single writer (app-level lock around ingest writes). | Local-first, one user; avoids "database is locked" between the watcher thread and HTTP handlers. |
| D3 | Money is **`price_cents INTEGER`** + `currency TEXT`. Never floats. Pydantic exposes `Decimal`. | Listing-price correctness. |
| D4 | SKU numbers come from a dedicated **`sku_sequences` counter row** (atomic `UPDATE … RETURNING`), never `MAX(code)+1`. | Two concurrent batch creations can never collide. |
| D5 | Enums are **`TEXT` + `CHECK` constraints** mirroring Python `StrEnum`s. | SQLite has no native enum; TEXT is greppable and Alembic-friendly. |
| D6 | AI output is **append-only** (`ai_generations`); the *current* editable values are denormalized onto `products`. | Re-generate / roll back / hand-edit without losing history; the review UI reads one row. |
| D7 | **Two-layer listing state:** denormalized `products.ebay_offer_id / ebay_listing_id / published_at` **plus** `product_listings` (one row per offer, survives relist/end). | Meets the Phase 2 "no major migration" requirement *and* handles a SKU being relisted. |
| D8 | Image hosting is **R2 public URLs only** — zero eBay image-upload calls (no Trading API). | Removes the most expensive eBay call class entirely. |
| D9 | Publishing uses **3 bulk stages** (`bulkCreateOrReplaceInventoryItem` → `bulkCreateOffer` → `bulkPublishOffer`), each chunked at ≤ 25. | `3 × ⌈N/25⌉` eBay calls per run: 100 items = 12 calls. |
| D10 | eBay **Business Policies** and **Taxonomy** are cached locally and refreshed on demand (3 + 1 + n calls), never per publish. | The publish path touches no account/taxonomy endpoint. |
| D11 | Category strategy: **sync the full tree once** (`GET /commerce/taxonomy/v1/category_tree/{tree_id}` → `ebay_categories`, 1 call) and fetch **aspects on demand per category** → `ebay_category_aspects`. AI-suggested categories are validated against this cache, never trusted blind. | 1 call to make the picker usable; aspect calls only for categories actually used. |
| D12 | Every stage records **per-item** eBay status/messages from inside the bulk response body; one bad item never aborts the batch. | eBay bulk responses are 207-style; item errors must be preserved verbatim. |
| D13 | Vision calls are cached by `input_hash` (prompt version + photo hashes + settings hash). | Re-running an unchanged product costs nothing. |
| D14 | **No auth** in Phase 1; server binds `127.0.0.1`; CORS limited to the Vite origin. | Explicitly out of scope, documented risk. |
| D15 | All timestamps stored **UTC**; UI renders local. | eBay returns UTC; avoids DST bugs in webhook processing. |
| D16 | Vision + storage sit behind **Protocol interfaces** (`VisionProvider`, `ObjectStorage`, `EbayClient`) resolved by a factory from env. | Tests use fakes; swap Gemini→other model or R2→S3 without touching services. |
| D17 | **`FIXED_PRICE` only**, quantity 1 per SKU (unique physical item). **Condition is a policy, not a suggestion:** the seller's notes are the only source that can say a new tier (`NEW` / `NEW_OTHER`), anything else defaults to `EBAY_DEFAULT_CONDITION` (`USED_EXCELLENT` — eBay's plain "Used", id 3000), the model's suggestion survives only when it is more conservative (for-parts), and the reviewer can still override it in the review UI. | Matches the single-used-item workflow and never invents a new-tier grade from photos; plain "Used" is the one used grade nearly every leaf category publishes (a granular default is what produced `25021`/`25002` on run 9). |
| D18 | **Label-first ingest contract:** a photo containing a valid SKU QR **always** closes the current product and opens a new one bound to that SKU; subsequent photos attach to it until the next QR photo. | Deterministic grouping rule; the operational workflow that guarantees ordering is documented in §11. |

---

## 1. Directory & File Structure

```
ebay-lister/
├── PLAN.md                        # this document
├── README.md                      # quickstart + phone/Syncthing setup + §11 shooting workflow
├── .env.example                   # see §6
├── .gitignore                     # data/, .env, node_modules, __pycache__, .venv
├── Makefile                       # dev shortcuts: make api, make web, make test, make migrate
│
├── data/                          # gitignored, auto-created on boot (see §2)
│
├── backend/
│   ├── pyproject.toml             # deps + ruff/black/mypy/pytest config
│   ├── alembic.ini
│   ├── alembic/
│   │   ├── env.py
│   │   └── versions/              # 0001_initial.py (all Phase-1 + Phase-2-ready tables)
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py                # app factory, CORS, routers, lifespan (dirs + watcher)
│   │   ├── core/
│   │   │   ├── config.py          # Settings (pydantic-settings), cached get_settings()
│   │   │   ├── logging.py         # console logger + request id
│   │   │   ├── paths.py           # DataPaths: inbox/processed/derived/labels/db; mkdir; relocate()
│   │   │   └── exceptions.py      # AppError hierarchy + handlers → uniform error body
│   │   ├── db/
│   │   │   ├── base.py            # Base, engine (WAL pragmas), SessionLocal, get_db()
│   │   │   ├── models.py          # re-export of all models (Alembic target)
│   │   │   └── enums.py           # StrEnums shared by models/schemas
│   │   ├── models/
│   │   │   ├── sku.py             # SkuSequence, SkuBatch, Sku
│   │   │   ├── product.py         # Product, ProductStatusHistory
│   │   │   ├── photo.py           # Photo
│   │   │   ├── ingestion.py       # IngestionRun
│   │   │   ├── ai.py              # AiGeneration, PromptTemplate
│   │   │   ├── publishing.py      # PublishRun, PublishItem
│   │   │   ├── ebay.py            # EbayPolicy, EbayCategory, EbayCategoryAspect,
│   │   │   │                      #   ProductListing, EbayNotification (Phase 2 tables)
│   │   │   └── settings.py        # AppSetting
│   │   ├── schemas/               # Pydantic v2 request/response models
│   │   │   ├── common.py          # Page[T], ErrorBody, Money
│   │   │   ├── sku.py  product.py  photo.py  ai.py  publish.py  ebay.py  settings.py
│   │   ├── api/
│   │   │   ├── deps.py            # get_db, get_app_settings, pagination params
│   │   │   └── v1/
│   │   │       ├── router.py      # mounts all sub-routers under /api/v1
│   │   │       ├── health.py  skus.py  ingest.py  products.py  ai.py
│   │   │       ├── publish.py  media.py  ebay.py  settings.py
│   │   │       └── webhooks.py    # Phase 2 route, registered but returns 501
│   │   ├── services/
│   │   │   ├── sku_service.py     # allocate_sequence, create_batch, void
│   │   │   ├── qr_service.py      # encode_qr_png(), decode_qr(image) w/ backend switch
│   │   │   ├── label_service.py   # reportlab sheets; LAYOUT_PRESETS registry (§10.5)
│   │   │   ├── image_service.py   # EXIF orient, downscale, thumbnail, sha256
│   │   │   ├── ingest_service.py  # scan_inbox(): sort → label-first QR grouping → move → persist
│   │   │   ├── vision/
│   │   │   │   ├── base.py        # VisionProvider protocol + VisionResult model
│   │   │   │   ├── gemini.py      # GeminiVisionProvider (structured JSON output)
│   │   │   │   ├── fake.py        # FakeVisionProvider for tests/dev
│   │   │   │   ├── factory.py     # get_vision_provider()
│   │   │   │   └── prompts.py     # PROMPT_V1 system+user template, JSON schema, seo_rules injection
│   │   │   ├── storage/
│   │   │   │   ├── base.py        # ObjectStorage protocol
│   │   │   │   ├── r2.py          # R2Storage (boto3, public URL builder)
│   │   │   │   └── fake.py        # LocalFakeStorage for tests
│   │   │   ├── listing_service.py # assemble editable draft DTO; apply human edits
│   │   │   ├── approval_service.py# validate-before-approve rules (storage_bin NOT required)
│   │   │   └── ebay/
│   │   │       ├── auth.py        # refresh-token → access token, expiry cache
│   │   │       ├── client.py      # httpx wrapper: retries, rate limits, call meter
│   │   │       ├── inventory.py   # bulkCreateOrReplaceInventoryItem
│   │   │       ├── offers.py      # bulkCreateOffer, bulkPublishOffer
│   │   │       ├── account.py     # business policies sync → cache
│   │   │       ├── taxonomy.py    # category tree + on-demand aspects → cache
│   │   │       ├── mapper.py      # Product(+Photos, Policies) → inventory/offer payloads
│   │   │       └── publisher.py   # orchestrates run: chunks, ledger, retries
│   │   └── workers/
│   │       ├── watcher.py         # watchdog Observer + debounce → ingest_service
│   │       └── jobs.py            # in-process background task registry (AI jobs)
│   ├── scripts/
│   │   ├── ebay_oauth_bootstrap.py# one-time: exchange auth code → refresh token
│   │   ├── seed_ebay_cache.py     # --policies --categories --aspects
│   │   ├── seed_prompt.py         # insert active PROMPT_V1 (model = gemini-3.5-flash-lite)
│   │   └── ingest_once.py         # CLI one-shot scan (same service as HTTP)
│   └── tests/
│       ├── conftest.py            # temp-file SQLite app fixture, settings override
│       ├── factories.py           # product/photo/sku factories
│       ├── unit/                  # sku, qr, label, mapper, chunker, approval rules
│       ├── integration/           # ingest pipeline, publish dry-run, API contract
│       └── fixtures/              # 8 test JPGs (3 QR-label photos, label-first order),
│                                  #   ai_response_ok.json, ai_response_bad.json,
│                                  #   ebay_bulk_inventory_ok.json, ebay_bulk_offers_partial_error.json
│
└── frontend/
    ├── package.json  vite.config.ts  tsconfig.json  tsconfig.node.json
    ├── tailwind.config.js  postcss.config.js  index.html
    ├── .env.example               # VITE_API_BASE_URL
    └── src/
        ├── main.tsx  App.tsx  index.css
        ├── api/
        │   ├── client.ts          # fetch wrapper, error normalization
        │   ├── endpoints.ts       # typed function per endpoint
        │   └── types.ts           # mirrors Pydantic schemas
        ├── components/
        │   ├── Layout.tsx  SideNav.tsx  StatusPill.tsx  EmptyState.tsx
        │   ├── PhotoCarousel.tsx  EditableText.tsx  MoneyInput.tsx
        │   ├── ItemSpecificsEditor.tsx  CategoryPicker.tsx  ConfirmDialog.tsx
        │   ├── PublishProgress.tsx  ErrorBanner.tsx  Toast.tsx
        ├── pages/
        │   ├── ReviewQueuePage.tsx     # /review   (primary workspace)
        │   ├── SkuLabelsPage.tsx       # /labels
        │   ├── IngestionPage.tsx       # /ingest
        │   ├── PublishPage.tsx         # /publish
        │   └── SettingsPage.tsx        # /settings
        ├── hooks/
        │   ├── useProducts.ts  useReviewQueue.ts  useIngestStatus.ts
        │   ├── usePublishRun.ts  useDebouncedCallback.ts
        └── lib/  (format.ts, constants.ts, cn.ts)
```

---

## 2. Local Data Directory Layout (`data/`, gitignored, auto-created on boot)

```
data/
├── inbox/                    # Syncthing target from the Pixel — watched
├── processed/
│   ├── SKU-0001/             # 01.jpg, 02.jpg … (chronological, zero-padded names)
│   ├── SKU-0002/
│   └── _unassigned/          # photos that arrived before any QR label (orphans)
├── derived/
│   ├── thumbs/               # {photo_id}.jpg (400 px) for the review UI
│   └── ai/                   # downscaled 1024 px copies sent to Gemini (prunable)
├── labels/
│   └── batch-2026-08-12-001.pdf
├── db/app.db  (+ app.db-wal, app.db-shm)
└── logs/app.log
```

---

## 3. SQLite Database Schema

### 3.1 Conventions
- `id INTEGER PRIMARY KEY AUTOINCREMENT` on all tables.
- All `*_at` columns are `DATETIME` in **UTC**; `created_at` / `updated_at` are `NOT NULL`.
- `JSON` columns map to SQLAlchemy `JSON` (SQLite TEXT + `json_valid` where practical).
- Enumerated columns are `TEXT NOT NULL` with a `CHECK (col IN (...))` constraint.
- Foreign keys are `ON DELETE`-explicit; `PRAGMA foreign_keys=ON` on every connection.
- Money: `INTEGER` cents + `currency TEXT` (D3).

### 3.2 Entity relationships

```
sku_sequences (counter)        sku_batches 1────N skus 1────1 products
                                                  │
                                                  ├──1:N photos
                                                  ├──1:N ai_generations
                                                  ├──1:N product_status_history
                                                  ├──1:N product_listings ─────(Phase 2 webhooks)
                                                  └──1:N publish_items ──N:1 publish_runs

ebay_policies / ebay_categories / ebay_categories_aspects   (standalone caches)
prompt_templates / app_settings                             (config + seed)
ebay_notifications                                          (Phase 2 inbox)
ingestion_runs                                              (audit)
```

### 3.3 Tables

#### `sku_sequences` — atomic per-prefix counter (D4)
| Column | Type | Constraints |
|---|---|---|
| `prefix` | TEXT | **PK** (e.g. `SKU`) |
| `separator` | TEXT | NOT NULL, DEFAULT `'-'` |
| `padding` | INTEGER | NOT NULL DEFAULT 4 |
| `next_number` | INTEGER | NOT NULL DEFAULT 1, CHECK ≥ 1 |
| `updated_at` | DATETIME | NOT NULL |

#### `sku_batches` — one generated label sheet
| Column | Type | Constraints |
|---|---|---|
| `id` | INTEGER | PK |
| `label` | TEXT | NULL — human name, e.g. "Aug restock" |
| `prefix` / `separator` | TEXT | NOT NULL |
| `start_number` | INTEGER | NOT NULL |
| `count` | INTEGER | NOT NULL, CHECK between 1 and 500 |
| `padding` | INTEGER | NOT NULL |
| `layout` | TEXT | NOT NULL DEFAULT `'avery_5160'` — key of `label_service.LAYOUT_PRESETS` |
| `qr_size_mm` | INTEGER | NOT NULL DEFAULT 25 |
| `include_text` | BOOLEAN | NOT NULL DEFAULT 1 (prints the SKU string under each QR) |
| `pdf_path` | TEXT | NULL (relative to `data/labels/`) |
| `created_at` | DATETIME | NOT NULL |

#### `skus`
| Column | Type | Constraints |
|---|---|---|
| `id` | INTEGER | PK |
| `code` | TEXT | **NOT NULL, UNIQUE** (`SKU-0001`) |
| `prefix` | TEXT | NOT NULL |
| `sequence_number` | INTEGER | NOT NULL |
| `batch_id` | INTEGER | NULL, FK → `sku_batches.id` ON DELETE SET NULL |
| `status` | TEXT | NOT NULL DEFAULT `'GENERATED'` CHECK IN (`GENERATED`,`ASSIGNED`,`VOID`) |
| `created_at` | DATETIME | NOT NULL |
| `assigned_at` / `voided_at` | DATETIME | NULL |

Indexes: `UNIQUE(prefix, sequence_number)`, `INDEX(status)`.

#### `products` — the unit of work (one physical item)
| Column | Type | Constraints / Notes |
|---|---|---|
| `id` | INTEGER | PK |
| `sku_id` | INTEGER | **NOT NULL, UNIQUE**, FK → `skus.id` ON DELETE RESTRICT |
| `sku_code` | TEXT | NOT NULL, UNIQUE (denormalized for joins/UI) |
| `status` | TEXT | NOT NULL DEFAULT `'DRAFT'` — see §3.4 |
| `title` | TEXT | NULL (AI draft → human edit) |
| `description` | TEXT | NULL |
| `brand` | TEXT | NULL |
| `category_id` | TEXT | NULL — eBay categoryId, validated against `ebay_categories` |
| `category_name` | TEXT | NULL |
| `category_path` | TEXT | NULL — e.g. "Clothing > Men > T-Shirts" |
| `item_specifics` | JSON | NOT NULL DEFAULT `{}` — `{"Brand":"Nike","Size":"L"}` |
| `condition_code` | TEXT | NULL — eBay condition enum/descriptor (`USED_GOOD`, `NEW_OTHER`, …); UI-selected, default `EBAY_DEFAULT_CONDITION` |
| `condition_description` | TEXT | NULL |
| `price_cents` | INTEGER | NULL, CHECK ≥ 0 |
| `currency` | TEXT | NOT NULL DEFAULT `'USD'` (`EBAY_DEFAULT_CURRENCY`) |
| `quantity` | INTEGER | NOT NULL DEFAULT 1 |
| `storage_bin` | TEXT | **NULL — optional.** Editable before *and* after approval/publish; **not** required to approve (A3) |
| `ebay_offer_id` | TEXT | NULL |
| `ebay_listing_id` | TEXT | NULL |
| `ebay_marketplace_id` | TEXT | NULL (e.g. `EBAY_US`) |
| `published_at` | DATETIME | NULL |
| `sold_at` / `ended_at` | DATETIME | NULL (Phase 2) |
| `last_ebay_sync_at` | DATETIME | NULL (Phase 2 webhook touch) |
| `ai_generated_at` | DATETIME | NULL |
| `archived_at` | DATETIME | NULL (soft delete) |
| `notes` | TEXT | NULL |
| `created_at` / `updated_at` | DATETIME | NOT NULL |

Indexes: `UNIQUE(sku_id)`, `UNIQUE(sku_code)`, `INDEX(status)`, `INDEX(storage_bin)`,
`INDEX(ebay_listing_id)`, `INDEX(ebay_offer_id)`, `INDEX(created_at)`.

#### `photos`
| Column | Type | Constraints / Notes |
|---|---|---|
| `id` | INTEGER | PK |
| `product_id` | INTEGER | NULL, FK → `products.id` ON DELETE CASCADE (**NULL = orphan**) |
| `status` | TEXT | NOT NULL DEFAULT `'INGESTED'` CHECK IN (`ORPHAN`,`INGESTED`,`EXCLUDED`,`UPLOADED`,`UPLOAD_FAILED`) |
| `original_path` | TEXT | NOT NULL — path relative to `data/inbox` at ingest |
| `stored_path` | TEXT | NOT NULL, UNIQUE — relative to `data/processed` |
| `thumbnail_path` | TEXT | NULL — relative to `data/derived/thumbs` |
| `filename` | TEXT | NOT NULL |
| `sha256` | TEXT | NOT NULL, UNIQUE (dedupe on re-scan) |
| `file_size_bytes` | INTEGER | NOT NULL |
| `width` / `height` | INTEGER | NULL |
| `captured_at` | DATETIME | NULL (UTC) |
| `captured_at_source` | TEXT | NULL CHECK IN (`EXIF`,`FILENAME`,`MTIME`) |
| `sort_index` | INTEGER | NOT NULL DEFAULT 0 — ordering within the product |
| `is_primary` | BOOLEAN | NOT NULL DEFAULT 0 |
| `qr_code` | TEXT | NULL — decoded SKU if this is a label photo |
| `is_qr_boundary` | BOOLEAN | NOT NULL DEFAULT 0 |
| `r2_key` / `r2_url` | TEXT | NULL |
| `r2_uploaded_at` | DATETIME | NULL |
| `ingested_at` | DATETIME | NOT NULL |

Indexes: `UNIQUE(sha256)`, `UNIQUE(stored_path)`, `INDEX(product_id, sort_index)`, `INDEX(status)`.

---

#### `ingestion_runs`
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER | PK |
| `trigger` | TEXT | CHECK IN (`WATCH`,`STARTUP`,`MANUAL`) |
| `status` | TEXT | CHECK IN (`RUNNING`,`COMPLETED`,`FAILED`) |
| `started_at` / `finished_at` | DATETIME | |
| `files_seen` / `files_processed` / `photos_linked` / `photos_orphaned` / `products_created` / `duplicates_skipped` | INTEGER | NOT NULL DEFAULT 0 |
| `error_count` | INTEGER | NOT NULL DEFAULT 0 |
| `last_error` | TEXT | NULL |
| `details` | JSON | per-file action log (capped at 500 entries) |

#### `ai_generations` — append-only audit; enables re-gen / rollback (D6)
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER | PK |
| `product_id` | INTEGER | NOT NULL, FK → `products.id` ON DELETE CASCADE |
| `provider` / `model` / `prompt_version` | TEXT | NOT NULL (`gemini` / `gemini-3.5-flash-lite` / `v1`) |
| `photo_count` | INTEGER | NOT NULL |
| `photo_ids` | JSON | ordered list of photos actually sent |
| `input_hash` | TEXT | NOT NULL — sha256(prompt_version + photo shas + settings hash); **INDEX** |
| `status` | TEXT | CHECK IN (`SUCCESS`,`ERROR`) |
| `result` | JSON | NULL — `{title, description, brand, category_suggestion, item_specifics, confidence}` |
| `raw_response` | TEXT | NULL (truncated to 64 KB) |
| `latency_ms` / `input_tokens` / `output_tokens` | INTEGER | NULL |
| `error_code` / `error_message` | TEXT | NULL |
| `triggered_by` | TEXT | CHECK IN (`UI`,`BULK`,`RETRY`) |
| `created_at` | DATETIME | NOT NULL |

Index: `INDEX(product_id, created_at)`.

#### `publish_runs` — one publish attempt set (the call-efficiency ledger)
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER | PK |
| `mode` | TEXT | CHECK IN (`DRY_RUN`,`LIVE`) |
| `trigger` | TEXT | CHECK IN (`UI`,`RETRY`) |
| `filter` | JSON | requested product ids / filter used |
| `requested_product_count` | INTEGER | NOT NULL |
| `chunk_size` | INTEGER | NOT NULL DEFAULT 25 |
| `estimated_ebay_calls` | INTEGER | NOT NULL |
| `actual_ebay_calls` | INTEGER | NOT NULL DEFAULT 0 — **metered in `ebay/client.py`** |
| `status` | TEXT | CHECK IN (`PENDING`,`RUNNING`,`COMPLETED`,`COMPLETED_WITH_ERRORS`,`FAILED`) |
| `started_at` / `finished_at` | DATETIME | |
| `error_summary` | TEXT | NULL |

#### `publish_items` — per-product, per-stage result (D12)
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER | PK |
| `run_id` | INTEGER | NOT NULL, FK → `publish_runs.id` ON DELETE CASCADE |
| `product_id` | INTEGER | NOT NULL, FK → `products.id` ON DELETE CASCADE |
| `stage` | TEXT | CHECK IN (`IMAGE_UPLOAD`,`INVENTORY_ITEM`,`OFFER`,`PUBLISH`,`DONE`) |
| `status` | TEXT | CHECK IN (`PENDING`,`SUCCESS`,`FAILED`,`SKIPPED`) |
| `ebay_http_status` | INTEGER | NULL |
| `ebay_errors` | JSON | `errors[]` copied from the bulk response body for this item |
| `offer_id` / `listing_id` | TEXT | NULL |
| `attempts` | INTEGER | NOT NULL DEFAULT 1 |
| `started_at` / `finished_at` | DATETIME | |

Constraint: `UNIQUE(run_id, product_id)`; `INDEX(status)`.

---

#### `ebay_policies` (cache — populated by `/api/v1/ebay/sync/policies`, 3 calls)
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER | PK |
| `policy_type` | TEXT | CHECK IN (`FULFILLMENT`,`PAYMENT`,`RETURN`) |
| `ebay_policy_id` | TEXT | NOT NULL |
| `name` / `description` | TEXT | |
| `marketplace_id` | TEXT | NOT NULL |
| `is_default` | BOOLEAN | NOT NULL DEFAULT 0 |
| `raw` | JSON | full API object |
| `fetched_at` | DATETIME | NOT NULL |

Constraint: `UNIQUE(policy_type, ebay_policy_id)`.

#### `ebay_categories` (cache — full tree, 1 call, D11)
`id` PK · `category_tree_id` TEXT NOT NULL · `category_id` TEXT NOT NULL · `name` TEXT NOT NULL ·
`parent_category_id` TEXT NULL · `full_path` TEXT NULL · `is_leaf` BOOLEAN · `marketplace_id` TEXT ·
`fetched_at` DATETIME
→ `UNIQUE(category_tree_id, category_id)`, `INDEX(name)`.

#### `ebay_category_aspects` (cache — fetched on demand, ≤10 categories per request)
`id` PK · `category_tree_id` · `category_id` · `aspect_name` · `required` BOOLEAN ·
`aspect_mode` TEXT (`FREE_TEXT`,`SELECTION_ONLY`) · `data_type` TEXT · `cardinality` TEXT
(`SINGLE`,`MULTI`) · `allowed_values` JSON · `fetched_at`
→ `UNIQUE(category_id, aspect_name)`.

#### `product_listings` — **Phase 2 gap-killer**, created in the Phase 1 migration
One row per eBay offer; carries the listing lifecycle across relist/end/sell without touching `products`.
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER | PK |
| `product_id` | INTEGER | NOT NULL, FK → `products.id` ON DELETE CASCADE |
| `marketplace_id` | TEXT | NOT NULL |
| `ebay_offer_id` | TEXT | NOT NULL |
| `ebay_listing_id` | TEXT | NULL (set at publish) |
| `offer_status` | TEXT | CHECK IN (`CREATED`,`PUBLISHED`,`ENDED`,`SOLD`,`SUSPENDED`,`ERROR`) |
| `listing_format` | TEXT | NOT NULL DEFAULT `'FIXED_PRICE'` |
| `quantity` / `quantity_sold` | INTEGER | NOT NULL DEFAULT 1 / 0 |
| `price_cents` | INTEGER | NULL |
| `listed_at` / `sold_at` / `ended_at` | DATETIME | NULL |
| `last_notification_at` | DATETIME | NULL (Phase 2) |
| `raw` | JSON | last known eBay payload |

→ `UNIQUE(marketplace_id, ebay_offer_id)`, `INDEX(product_id)`, `INDEX(ebay_listing_id)`.

#### `ebay_notifications` — **Phase 2 inbox**, created in the Phase 1 migration
`id` PK · `notification_id` TEXT **UNIQUE** · `topic` TEXT · `event_date` DATETIME ·
`signature_valid` BOOLEAN · `payload` JSON NOT NULL · `received_at` DATETIME NOT NULL ·
`process_status` TEXT CHECK IN (`PENDING`,`PROCESSED`,`IGNORED`,`FAILED`) ·
`processed_at` DATETIME NULL · `error` TEXT · `related_sku` TEXT · `related_listing_id` TEXT
→ `INDEX(process_status, received_at)`.

#### `product_status_history`
`id` PK · `product_id` FK ON DELETE CASCADE · `from_status` TEXT NULL · `to_status` TEXT NOT NULL ·
`reason` TEXT · `actor` TEXT CHECK IN (`SYSTEM`,`USER`,`EBAY_WEBHOOK`) · `created_at` DATETIME
→ `INDEX(product_id, created_at)`. Phase 2's dashboard activity feed reads this.

#### `app_settings` — configurable rules (seeded in Step 1)
`key` TEXT **PK** · `value` JSON NOT NULL · `description` TEXT · `updated_at` DATETIME

Seeded keys:
| Key | Seeded value (Phase 1) |
|---|---|
| `listing.defaults` | `{"currency":"USD","quantity":1,"listing_format":"fixed_price","condition_code":"USED_GOOD","condition_selectable":true}` |
| `listing.seo_rules` | `{"title_max_chars":80,"title_case":"title","no_all_caps":true,"no_keyword_stuffing":true,"banned_phrases":[],"description_sections":["hook","condition_notes","features","measurements","shipping"],"description_format":"plain_text","required_specifics":["Brand","Type"],"max_specifics":15}` — **owner supplies the exact constraints in Step 4** |
| `vision.defaults` | `{"provider":"gemini","model":"gemini-3.5-flash-lite","max_images":8,"temperature":0.4,"prompt_version":"v1"}` |
| `ebay.default_policies` | `{"fulfillment":"","payment":"","return":"","merchant_location_key":""}` — filled from the policy cache |
| `ebay.marketplace` | `{"marketplace_id":"EBAY_US","category_tree_id":"0","currency":"USD"}` — overridable by env (§10.1) |
| `sku.defaults` | `{"prefix":"SKU","padding":4,"separator":"-","layout":"avery_5160"}` |
| `ingest.photo_extensions` | `[".jpg",".jpeg",".png",".webp"]` |
| `ebay.postage_presets` | `{"default":"small_parcel","presets":{"large_letter":{"label":"Large Letter","fulfillment_policy_id":""},"small_parcel":{...},"medium_parcel":{...},"tracked":{...}}}` — added by `0007_postage_presets` (roadmap P3); blank ids inherit `ebay.default_policies['fulfillment']`, `default` names the class an item that names none ships under, and built-ins are re-added on read so the document can never lose them |

#### `prompt_templates` — prompt/model hot-swap (D16)
`id` PK · `name` TEXT · `version` TEXT · `provider` TEXT · `model` TEXT ·
`system_prompt` TEXT NOT NULL · `user_prompt_template` TEXT NOT NULL · `response_schema` JSON NOT NULL ·
`is_active` BOOLEAN · `created_at` DATETIME → `UNIQUE(name, version)`.
Seeded by `scripts/seed_prompt.py` as `name='listing', version='v1', provider='gemini', model='gemini-3.5-flash-lite', is_active=1`.

### 3.4 Status enums (canonical)

| Enum | Values |
|---|---|
| `SkuStatus` | `GENERATED`, `ASSIGNED`, `VOID` |
| `ProductStatus` | `DRAFT`, `APPROVED`, `PUBLISHING`, `PUBLISH_FAILED`, `PUBLISHED`, `SOLD`, `ENDED`, `ARCHIVED` |
| `PhotoStatus` | `ORPHAN`, `INGESTED`, `EXCLUDED`, `UPLOADED`, `UPLOAD_FAILED` |
| `PublishStage` | `IMAGE_UPLOAD`, `INVENTORY_ITEM`, `OFFER`, `PUBLISH`, `DONE` |
| `ListingFormat` | `FIXED_PRICE` (only value in Phase 1 — D17) |

> All five Phase 2 states (`DRAFT`, `APPROVED`, `PUBLISHED`, `SOLD`, `ENDED`) exist in the **initial** migration; Phase 2 webhooks only *move* rows — they never alter the schema.

### 3.5 Phase 2 readiness checklist
- [x] `status` with all five required states (+ `PUBLISHING`, `PUBLISH_FAILED`, `ARCHIVED`)
- [x] `ebay_offer_id`, `ebay_listing_id`, `published_at` on `products`
- [x] `storage_bin`, `price_cents` on `products`
- [x] `product_listings` for offer history / relist
- [x] `ebay_notifications` inbox + `process_status` for 0-poll webhook ingestion
- [x] `product_status_history` for the activity feed
- [x] `last_ebay_sync_at` to show cache staleness on the dashboard

---

## 4. FastAPI API Surface

**Conventions**
- All routes under `/api/v1`; JSON only except media/PDF streams.
- Pagination: `?page=1&page_size=50` → `{items, total, page, page_size}`.
- Errors: `{"error": {"code": "EBAY_BULK_ITEM_ERROR", "message": "…", "details": {…}}}`, HTTP 4xx/5xx.
- Long operations (AI bulk, publish run) return `202` + a job/run id; the frontend polls the run resource (SSE is an optional Phase 1.5 add-on).
- Every eBay call is metered in `ebay/client.py` and attributed to a `publish_run`.

### 4.1 System
| Method | Path | Purpose | Ext. calls |
|---|---|---|---|
| GET | `/api/v1/health` | liveness + version + DB check + data-dir check | 0 |
| GET | `/api/v1/config` | safe runtime config for the UI (defaults, `ebay_configured`, `r2_configured`, marketplace, currency) | 0 |
| GET | `/api/v1/stats` | counts by status, pending review, approved-not-published | 0 |

### 4.2 SKU labels (Module 1)
| Method | Path | Purpose | Ext. calls |
|---|---|---|---|
| POST | `/api/v1/skus/batches` | create batch `{prefix?, count, start_number?, padding?, separator?, layout?, qr_size_mm?, label?}` → codes + batch id | 0 |
| GET | `/api/v1/skus/batches` | list batches (paginated) | 0 |
| GET | `/api/v1/skus/batches/{batch_id}` | batch detail + its SKUs | 0 |
| GET | `/api/v1/skus/batches/{batch_id}/label-sheet.pdf` | stream the generated PDF (reuses `pdf_path`) | 0 |
| POST | `/api/v1/skus/batches/{batch_id}/regenerate` | force PDF rebuild (layout/qr size change) | 0 |
| GET | `/api/v1/skus` | list/filter SKUs (`status`, `q`, `batch_id`) | 0 |
| GET | `/api/v1/skus/{code}` | single SKU + linked product | 0 |
| GET | `/api/v1/skus/{code}/label.pdf` | single-label PDF | 0 |
| POST | `/api/v1/skus/{code}/void` | void an unused SKU | 0 |
| POST | `/api/v1/skus/batches/{batch_id}/void-unassigned` | void remaining unused codes in a batch | 0 |

### 4.3 Ingestion (Module 2)
| Method | Path | Purpose | Ext. calls |
|---|---|---|---|
| POST | `/api/v1/ingest/scan` | one-shot scan of `INBOX_DIR` → run id + report (`?dry_run=true` supported) | 0 |
| GET | `/api/v1/ingest/status` | watcher running?, watched dir, queue depth, last event time | 0 |
| POST | `/api/v1/ingest/watcher/start` \| `/stop` | toggle the watchdog observer | 0 |
| GET | `/api/v1/ingest/runs` | run history | 0 |
| GET | `/api/v1/ingest/runs/{run_id}` | run detail + per-file actions | 0 |
| GET | `/api/v1/ingest/orphans` | photos with `product_id IS NULL` | 0 |
| POST | `/api/v1/ingest/orphans/{photo_id}/assign` | attach an orphan photo to `{sku}` or `{product_id}` | 0 |

### 4.4 Products & Review Queue (Module 4 backend)
| Method | Path | Purpose | Ext. calls |
|---|---|---|---|
| GET | `/api/v1/products` | filter `status`, `q`, `storage_bin`, `has_ai`, sort, paginate | 0 |
| GET | `/api/v1/products/{product_id}` | full draft (product + ordered photos + latest AI result) | 0 |
| PATCH | `/api/v1/products/{product_id}` | edit title, description, brand, category, `item_specifics`, `price`, `currency`, `condition_code`, `storage_bin`, `notes` | 0 |
| PUT | `/api/v1/products/{product_id}/photos/order` | set `{photo_ids: []}` ordering + primary | 0 |
| POST | `/api/v1/products/{product_id}/photos/{photo_id}/exclude` | drop a bad photo from the listing | 0 |
| POST | `/api/v1/products/{product_id}/approve` | validate (§ below) → `APPROVED` | 0 |
| POST | `/api/v1/products/{product_id}/unapprove` | `APPROVED` → `DRAFT` | 0 |
| POST | `/api/v1/products/{product_id}/archive` | soft delete | 0 |
| GET | `/api/v1/products/{product_id}/history` | status history | 0 |
| GET | `/api/v1/review-queue` | convenience: `DRAFT` products needing review + counts | 0 |
| GET | `/api/v1/media/photos/{photo_id}?size=thumb\|full` | FileResponse from `data/derived` / `data/processed` | 0 |

**Approve validation rules (`approval_service`)** — *`storage_bin` is deliberately NOT in this list (A3)*

| Check | Rule | Error field |
|---|---|---|
| status | must be `DRAFT` | `status` |
| title | 1–80 chars, non-blank | `title` |
| price | `price_cents > 0` | `price` |
| condition | `condition_code` set (backend default `USED_EXCELLENT`, notes may set a new tier) | `condition_code` |
| category | `category_id` present **and** exists in `ebay_categories` | `category_id` |
| photos | ≥ 1 photo with `status != EXCLUDED` | `photos` |
| policies | fulfillment/payment/return + `merchant_location_key` resolvable from cache/env | `policies` |
| ~~storage_bin~~ | ~~required~~ → **optional; editable at any time, including after `PUBLISHED`** | — |

Failures return `422` with a per-field `details` map the UI renders inline. `storage_bin` may be set, changed, or cleared on a `DRAFT`, `APPROVED`, `PUBLISHING`, or `PUBLISHED` product via `PATCH /api/v1/products/{id}`.

---

### 4.5 Vision AI (Module 3)
| Method | Path | Purpose | Ext. calls |
|---|---|---|---|
| POST | `/api/v1/products/{product_id}/generate` | generate draft (`?force=true` bypasses the `input_hash` cache; `?async=true` → job) | 1 Gemini |
| POST | `/api/v1/ai/jobs` | bulk generate `{product_ids: []}` (max 20) → job id | N Gemini |
| GET | `/api/v1/ai/jobs/{job_id}` | job progress (`pending/running/done/failed`, per-product results) | 0 |
| GET | `/api/v1/products/{product_id}/generations` | generation history | 0 |
| POST | `/api/v1/products/{product_id}/generations/{gen_id}/apply` | roll back to an older AI output | 0 |
| POST | `/api/v1/ai/preview-prompt` | render the exact prompt + payload without calling the model (debugging) | 0 |
| GET/PUT | `/api/v1/ai/prompt-templates` | list / activate a prompt version (swaps `provider`/`model`) | 0 |

*Default model: `gemini-3.5-flash-lite` (`GEMINI_MODEL`, `app_settings.vision.defaults`, `prompt_templates.model`).* Images are downscaled to `AI_IMAGE_MAX_DIMENSION`, capped at `GEMINI_MAX_IMAGES`, primary photo first; `listing.seo_rules` is interpolated into the prompt as structured constraints.

### 4.6 Publishing (Module 5)
| Method | Path | Purpose | Ext. calls |
|---|---|---|---|
| POST | `/api/v1/publish/estimate` | `{product_ids?}` → `{items, inventory_calls, offer_calls, publish_calls, total_ebay_calls, image_uploads}` | 0 |
| POST | `/api/v1/publish/run` | `{all_approved?: true, product_ids?, dry_run?: bool}` → run id | `3·⌈N/25⌉` eBay + `N·images` R2 PUTs |
| GET | `/api/v1/publish/runs` \| `/runs/{run_id}` | run list / detail with per-item status | 0 |
| GET | `/api/v1/publish/runs/{run_id}/items` | per-product stage results + eBay error bodies | 0 |
| POST | `/api/v1/publish/runs/{run_id}/retry-failed` | new run covering only failed items | varies |
| POST | `/api/v1/products/{product_id}/publish` | single-item convenience path (still batched internally) | ≤ 3 eBay |

**Publish pipeline (per run)**
1. Load `APPROVED` products → re-validate cheaply (no network).
2. Upload each product's photos to R2 (one PUT per image, skipped when `r2_url` is cached) → `imageUrls[]`.
3. Chunk ≤ 25 → `bulkCreateOrReplaceInventoryItem` (SKU = product SKU).
4. Chunk ≤ 25 → `bulkCreateOffer` (cached default policies + `merchantLocationKey`, `listing_format=FIXED_PRICE`, `quantity=1`) → store `offerId` on `product_listings`.
5. Chunk ≤ 25 offer ids → `bulkPublishOffer` → parse `listingId` per offer.
6. Write `products.ebay_offer_id / ebay_listing_id / published_at`, `status = PUBLISHED`; per-item failures → `PUBLISH_FAILED` with the eBay error JSON stored.
7. Assert `publish_runs.actual_ebay_calls == estimated_ebay_calls` (mismatch → warning log + `error_summary`).

`storage_bin` is **not** sent to eBay and **not** required to publish; it is a local locating aid only.

### 4.7 eBay cache & auth
| Method | Path | Purpose | Ext. calls |
|---|---|---|---|
| GET | `/api/v1/ebay/auth/status` | token present/expires_at, env, marketplace, cache freshness | 0 |
| POST | `/api/v1/ebay/auth/refresh` | force an access-token refresh | 1 |
| POST | `/api/v1/ebay/sync/policies` | pull fulfillment/payment/return policies → `ebay_policies` | 3 |
| POST | `/api/v1/ebay/sync/categories` | `{tree_id?}` → full category tree → `ebay_categories` | 1 |
| POST | `/api/v1/ebay/sync/aspects` | `{category_ids: []}` → on-demand aspects (≤ 10) | n |
| GET | `/api/v1/ebay/policies` | cached policies by type | 0 |
| GET | `/api/v1/ebay/categories?q=` | cached category search for the UI picker | 0 |
| GET | `/api/v1/ebay/categories/{category_id}/aspects` | cached aspects + allowed values | 0 (auto-syncs once if missing) |
| GET | `/api/v1/ebay/categories/{category_id}/conditions` | Sell Metadata's `get_item_condition_policies` → allowed grades + labels | 0 (1 per leaf category, then cached) |
| GET | `/api/v1/ebay/postage-presets` | `ebay.postage_presets` → parcel classes + the account default (roadmap P3) | 0 |

### 4.7b Inventory management (`/inventory`)
The read side is local; the write side is priced per action.

| Method | Path | Purpose | Ext. calls |
|---|---|---|---|
| GET | `/api/v1/inventory` | `?q=&state=&sort=&page=&page_size=` → rows + KPI counts (`LIVE`, `OUT_OF_STOCK`, `ENDED`, `SOLD`, `NOT_LISTED`) | 0 |
| GET | `/api/v1/inventory/{product_id}` | one row + its listing photos (drawer) | 0 |
| PATCH | `/api/v1/inventory/{product_id}` | price/quantity only → `bulkUpdatePriceQuantity` (a quantity edit carries both `shipToLocationAvailability.quantity` and `offers[].availableQuantity`); copy (title, description, condition, category, brand/MPN, item specifics) → `createOrReplaceInventoryItem` + `updateOffer` (`listingDescription` included) | 1 or 2 |
| POST | `/api/v1/inventory/{product_id}/end` | `withdraw` the offer → product `ENDED` (+ audit row) | 1 |
| POST | `/api/v1/inventory/sync` | reconcile every listing: item pages + **one offer lookup per SKU** + order pages | `1 + ⌈items/100⌉ + N_skus + ⌈orders/100⌉` (leading `1` = token exchange; capped by `EBAY_SYNC_MAX_PAGES`) |
| POST | `/api/v1/inventory/{product_id}/sync` | reconcile one listing: item + offer lookup + orders page | 3 |

**State rules (derived, never stored)**
1. `LIVE` — offer `PUBLISHED` with quantity ≥ 1.
2. `OUT_OF_STOCK` — offer `PUBLISHED` with quantity 0 (eBay keeps a sold-out offer live).
3. `SOLD` — the offer sold out (`units_sold > 0` at quantity 0) or eBay reports `SOLD`; the product moves to `SOLD` with `actor=EBAY`.
4. `ENDED` — the offer was withdrawn (locally via `/end`, or detected by sync).
5. `NOT_LISTED` — no offer yet (draft/approved stock).

**Sync properties**
- `GET /sell/inventory/v1/inventory_item` and `GET /sell/fulfillment/v1/order` are paged (`EBAY_SYNC_PAGE_SIZE`) and hard-capped (`EBAY_SYNC_MAX_PAGES`).
- The **offer collection cannot be paged**: eBay requires `sku` and answers `25707` ("missing or invalid sku") without one, so offers are read with one metered lookup per SKU, deduplicated across eBay's inventory items and our rows (`sku_code.strip()`). A run therefore costs `1 + ⌈items/100⌉ + N_skus + ⌈orders/100⌉` calls (the leading `1` is the OAuth token exchange, which the meter books separately).
- A `404` on a SKU's offers means the inventory item has no offer yet — a state (`NOT_LISTED`), never a failure.
- One refused SKU (a malformed local SKU → `25707`) is recorded in `errors` and on that row's `last_sync_error`; the rest of the catalogue still syncs.
- `quantity_sold` comes from `GET /sell/fulfillment/v1/order` filtered to `EBAY_SALES_LOOKBACK_DAYS`; refunded orders do not count.
- A `403` on the orders feed (a refresh token minted before `sell.fulfillment`) degrades the run: quantity/status still sync and the response carries `orders_error`.
- An omitted eBay quantity means "unknown", never `0` — a partial response can never mark the catalogue sold out.
- Status transitions coming from eBay are appended to `product_status_history` with `actor=EBAY`.

**Migration 0005** relaxes `products.quantity` to `>= 0` (sold-out is storable; "never publish a 0" stays a mapper rule) and adds `product_listings.last_synced_at` / `last_sync_error` + an `offer_status` index.


### 4.8 Settings & Phase 2 stubs
| Method | Path | Purpose |
|---|---|---|
| GET/PUT | `/api/v1/settings` | `app_settings` groups (defaults, `listing.seo_rules`, policies, prompt) |
| POST | `/api/v1/settings/storage/test` | `put` + `head` on R2 with a temp key |
| POST | `/api/v1/ebay/notifications` | **Phase 2** webhook receiver — Phase 1 returns `501 NOT_IMPLEMENTED` |
| GET | `/api/v1/listings` | **Phase 2** active-listings feed — Phase 1 returns `501 NOT_IMPLEMENTED` |

### 4.9 Frontend routes
| Route | Page |
|---|---|
| `/` → redirect `/review` | — |
| `/review` | Review Queue: photo carousel, editable title/description/specifics, price, **condition (defaults `USED_EXCELLENT`)**, **optional storage bin**, Approve, `j/k` + `a` shortcuts, filters |
| `/labels` | Create SKU batch, preview codes, download label PDF |
| `/ingest` | Watcher status, manual scan, run history, orphan tray + assign |
| `/publish` | Estimate calls, dry-run, live run progress, per-item eBay errors, published table |
| `/inventory` | Live listings: KPI states, search/filter, inline price + quantity edits (1 call), drawer editing every listing field (2 calls), end listing, sync from eBay |
| `/settings` | API/R2/auth status, cache refresh buttons, defaults, `listing.seo_rules` editor, active prompt |

---

## 5. Service Boundaries (interfaces we code against)

```python
class VisionProvider(Protocol):
    async def generate_listing(self, images: list[ImageInput],
                               context: ListingContext) -> VisionResult: ...

class ObjectStorage(Protocol):
    def upload(self, local_path: Path, key: str, content_type: str) -> str:  # -> public URL
        ...
    def exists(self, key: str) -> bool: ...

class EbayClient(Protocol):
    async def bulk_create_inventory(self, items: list[dict]) -> BulkResponse: ...
    async def bulk_create_offers(self, offers: list[dict]) -> BulkResponse: ...
    async def bulk_publish_offers(self, offer_ids: list[str]) -> BulkResponse: ...
```

`VisionResult` is a validated Pydantic model: the Gemini adapter must schema-validate the response and raise `VisionSchemaError` on violation (1 retry, then `ai_generations.status = ERROR`). Model + prompt live in `prompt_templates`, so swapping `gemini-3.5-flash-lite` for another model is a data change, not a code change.

---

## 6. `.env.example`

Also committed at the repo root as `.env.example`; copy to `backend/.env` (or export) at setup.

```dotenv
# ── App ──────────────────────────────────────────────
APP_ENV=development                  # development | production
APP_HOST=127.0.0.1                   # local-only bind (no auth in Phase 1)
APP_PORT=8000
APP_LOG_LEVEL=INFO
CORS_ORIGINS=http://127.0.0.1:5173,http://localhost:5173

# ── Database & data dirs ─────────────────────────────
DATABASE_URL=sqlite:///./data/db/app.db
DATA_DIR=./data
INBOX_DIR=./data/inbox               # Syncthing target from the Pixel
PROCESSED_DIR=./data/processed
DERIVED_DIR=./data/derived
LABELS_DIR=./data/labels
LOG_DIR=./data/logs

# ── Ingestion / photos ───────────────────────────────
WATCHER_ENABLED=true
WATCHER_POLL_INTERVAL_SECONDS=5
WATCHER_DEBOUNCE_SECONDS=2
PHOTO_EXTENSIONS=.jpg,.jpeg,.png,.webp
PHOTO_MAX_DIMENSION=2000             # stored/normalized long edge
THUMBNAIL_MAX_DIMENSION=400
AI_IMAGE_MAX_DIMENSION=1024          # downscale before sending to Gemini
EXIF_TIMEZONE_OFFSET=-05:00          # applied when EXIF carries no offset

# ── QR ───────────────────────────────────────────────
QR_DECODER=zxing                     # zxing | pyzbar  (zxing-cpp ships wheels)
QR_MIN_ERROR_CORRECTION=H
QR_PREPROCESS=true                   # grayscale + adaptive threshold + upscale pass
QR_BOUNDARY_RULE=label_first         # D18/A2: QR label photo starts a product, next QR closes it

# ── SKU defaults / label sheet ───────────────────────
SKU_DEFAULT_PREFIX=SKU
SKU_DEFAULT_PADDING=4
SKU_SEPARATOR=-
LABEL_LAYOUT=avery_5160              # avery_5160 | avery_5163 | letter_grid_3x10 | a4_grid_3x8 | a4_grid_4x10
LABEL_QR_SIZE_MM=25

# ── Vision AI (Gemini) ───────────────────────────────
VISION_PROVIDER=gemini               # gemini | fake
GEMINI_API_KEY=
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_API_BASE_URL=https://generativelanguage.googleapis.com
GEMINI_TIMEOUT_SECONDS=90
GEMINI_MAX_IMAGES=8                  # photos per request (primary first)
GEMINI_MAX_RETRIES=2
GEMINI_TEMPERATURE=0.4
GEMINI_PROMPT_VERSION=v1
GEMINI_DAILY_CALL_BUDGET=200         # soft guard: refuse bulk generate beyond this
GEMINI_VALIDATE_MODEL_ON_STARTUP=true

# ── Cloudflare R2 (S3-compatible) ────────────────────
R2_ACCOUNT_ID=
R2_ACCESS_KEY_ID=
R2_SECRET_ACCESS_KEY=
R2_BUCKET=
R2_ENDPOINT_URL=                     # https://<account_id>.r2.cloudflarestorage.com
R2_PUBLIC_BASE_URL=                  # https://cdn.yourdomain.com (custom domain or r2.dev)
R2_KEY_PREFIX=ebay/
R2_REGION=auto
R2_CACHE_CONTROL=public, max-age=31536000, immutable

# ── eBay ─────────────────────────────────────────────
EBAY_ENV=sandbox                     # sandbox | production
EBAY_CLIENT_ID=
EBAY_CLIENT_SECRET=
EBAY_REFRESH_TOKEN=
EBAY_REDIRECT_URI=                   # only for scripts/ebay_oauth_bootstrap.py
EBAY_MARKETPLACE_ID=EBAY_US          # EBAY_GB / EBAY_DE / … to change locale
EBAY_CATEGORY_TREE_ID=0
EBAY_LISTING_FORMAT=fixed_price      # Phase 1: fixed price only
EBAY_MERCHANT_LOCATION_KEY=
EBAY_FULFILLMENT_POLICY_ID=
EBAY_PAYMENT_POLICY_ID=
EBAY_RETURN_POLICY_ID=
EBAY_DEFAULT_CONDITION=USED_EXCELLENT  # eBay's plain "Used"; selectable per item in the review UI
EBAY_DEFAULT_CURRENCY=USD            # GBP for EBAY_GB
EBAY_BULK_CHUNK_SIZE=25              # eBay hard max
EBAY_MAX_RETRIES=3
EBAY_RETRY_BACKOFF_SECONDS=2
EBAY_REQUEST_TIMEOUT_SECONDS=30
EBAY_MAX_IMAGES_PER_LISTING=12

# ── Phase 2 (webhooks) — unused in Phase 1 ───────────
EBAY_WEBHOOK_VERIFICATION_TOKEN=
EBAY_WEBHOOK_PUBLIC_URL=
```

Frontend `frontend/.env.example`:
```dotenv
VITE_API_BASE_URL=http://127.0.0.1:8000/api/v1
```

**Platform note:** `pyzbar` needs the `zbar` shared library (`brew install zbar`); `zxing-cpp` ships prebuilt wheels and is therefore the default decoder.

---

## 7. Phase 1 Build Order (6 sequential, independently testable steps)

Each step ends with runnable code, tests, and a manual smoke check. No step depends on a later step.

### Step 1 — Foundation & Skeleton (backend + frontend shell)
**Build:** `pyproject.toml`, `core/config.py`, `core/paths.py`, `core/logging.py`, `core/exceptions.py`,
`db/base.py` (WAL pragmas), **all** SQLAlchemy models, `alembic/versions/0001_initial.py` (every table in §3.3,
including the Phase 2 tables), seed data (`app_settings` keys in §3.3 incl. `listing.seo_rules` and
`vision.defaults.model = gemini-3.5-flash-lite`), `main.py` (lifespan creates data dirs), `/health`, `/config`,
CORS, pytest fixtures, ruff/mypy config. Frontend: Vite + TS + Tailwind shell, `Layout`/`SideNav`, `api/client.ts`,
API-status pill, 5 placeholder pages.
**Definition of Done:** `alembic upgrade head` creates `data/db/app.db` with all 17 tables; `GET /api/v1/health` = 200;
`/docs` lists only system routes; `npm run dev` shows the shell with a green status pill; `pytest -q` green;
`app_settings` and `prompt_templates` seed rows present with the locked defaults.
**External calls:** 0.

### Step 2 — QR SKU Label Generator (Module 1)
**Build:** `sku_service` (atomic `next_number` allocation via `UPDATE … RETURNING`), `qr_service.encode_qr_png`,
`label_service` (`LAYOUT_PRESETS` registry: `avery_5160` Letter 3×10, `avery_5163`, `letter_grid_3x10`,
`a4_grid_3x8`, `a4_grid_4x10`; QR + printed SKU text per cell), SKU/batch endpoints,
`SkuLabelsPage` (form → codes table → "Download PDF").
**Definition of Done:** create a 30-label batch → PDF opens, a phone camera decodes the exact SKU string on label #1
and #30; two concurrent 25-item batches produce 50 unique sequential codes (threaded test); `void` never recycles a code;
the batch list survives a restart and serves the cached `pdf_path`; switching `LABEL_LAYOUT` to an A4 preset regenerates
a correctly paginated sheet.
**External calls:** 0.

### Step 3 — Photo Ingestion & QR Slicer (Module 2)
**Build:** `qr_service.decode` (zxing default, pyzbar fallback, preprocess pass), `image_service`
(EXIF orient → readable `captured_at`, downscale, thumbnail, sha256), `ingest_service.scan_inbox`
(chronological sort → sha256 dedupe → **label-first grouping per D18/A2**: a QR-label photo closes any open product,
creates a new product bound to that SKU, and every following non-QR photo attaches to it until the next QR photo →
move to `processed/{sku}/` as `01.jpg…`, orphans → `processed/_unassigned/` → write `ingestion_runs`),
`workers/watcher.py` (watchdog + debounce, single-flight lock), ingest endpoints, orphan endpoints,
`/media/photos/{id}`, `IngestionPage` (which documents the label-first shooting order inline).
**Definition of Done:** drop the 8-photo fixture set (`QR-label-1, 3 photos, QR-label-2, 3 photos`) in `inbox/` →
exactly 2 products created with 3 photos each, correct `sort_index`, label photos flagged `is_qr_boundary` and excluded
from the listing image set, files moved, rerunning `scan` is idempotent (0 new photos), a photo dropped while the watcher
runs is ingested within ~7 s, duplicate file ignored by `sha256`, and a pre-QR photo lands in the orphan tray.
**External calls:** 0.
**Status:** ✅ done — `qr_service.decode` (zxing → pyzbar → preprocess), `image_service`
(EXIF `captured_at`, 2000 px archive + 400 px thumb + 1024 px AI copy, sha256), `ingest_service`
(two-phase plan/apply behind a single-flight lock, label-first grouping, orphan parking and
assignment), `workers/watcher.py` (watchdog + debounce, start/stop at runtime), `/api/v1/ingest/*`,
`/api/v1/media/photos/{id}`, migration `0002_ingest_vocabulary`, the `/ingest` page and 31 tests
(113 in the suite).

---

### Step 4 — Vision AI Listing Engine (Module 3)
**Build:** `vision/base.py` (`VisionProvider`, `VisionResult`), `vision/prompts.py` (PROMPT_V1 + JSON schema:
`title ≤80`, `description`, `brand`, `category_suggestion`, `item_specifics`, `confidence`) that **interpolates
`app_settings.listing.seo_rules`** as explicit constraints, `vision/gemini.py` (model from `GEMINI_MODEL` /
`prompt_templates.model` — default **`gemini-3.5-flash-lite`**; structured JSON output, timeout, retries,
schema validation, optional startup model check), `vision/fake.py`, `factory.py`, `ai_generations` persistence +
`input_hash` cache, background job registry for bulk, endpoints (generate/jobs/history/apply/preview-prompt/
prompt-templates), `seed_prompt.py` CLI.
**Definition of Done:** with `VISION_PROVIDER=fake`, tests cover the happy path, invalid-JSON retry→`ERROR`, and the
cache hit (second call = 0 model calls); with a real key, one product's photos yield a ≤80-char title, a description
that follows the `listing.seo_rules` section order, a brand, a category suggestion, and ≥5 item specifics — persisted to
`products` and the raw response to `ai_generations` with latency/tokens; editing `listing.seo_rules` measurably changes
`preview-prompt` output with no model call; activating a different `prompt_templates` row changes provider/model without
code edits.
**External calls:** 1 Gemini request per photo set (0 on cache hit).

### Step 5 — Local Review Queue (Module 4)
**Build:** `listing_service` draft assembly, `approval_service` rules per §4.4 (**`storage_bin` never required**),
PATCH/approve/unapprove endpoints, photo reorder/primary/exclude, `/review-queue`, `/stats`, `/media` wiring;
`ReviewQueuePage` (photo carousel, inline-editable title/description, `ItemSpecificsEditor`, `MoneyInput`,
condition select defaulting to `USED_EXCELLENT`, **optional storage-bin input**, Approve with inline 422 errors,
`j/k`/`a` shortcuts, filters, bulk "Generate AI" button).
**Definition of Done:** editing title + price + **(optionally)** bin persists across reload; Approve on a product with
**no storage bin succeeds** and flips to `APPROVED`; Approve on a product missing a price returns 422 with a field-level
message rendered inline and status stays `DRAFT`; setting/changing/clearing `storage_bin` works on a `DRAFT` **and** on a
`PUBLISHED` product; the approved product leaves the queue and increments `/api/v1/stats`; `product_status_history` has one
row per transition; image reordering persists and drives the carousel order.
**External calls:** 0.

### Step 6 — R2 Hosting + Call-Efficient eBay Publisher (Module 5)
**Build:** `storage/base.py` + `r2.py` (boto3 upload, `R2_PUBLIC_BASE_URL` join, skip-if-exists) + `fake.py`;
`ebay/auth.py` (refresh-token → cached access token), `ebay/client.py` (httpx, retries, rate limits, **call meter**),
`ebay/account.py` / `taxonomy.py` cache sync (policies 3 calls; full category tree 1 call; aspects on demand) +
`seed_ebay_cache.py`, `ebay/mapper.py` (product + photos + policies → `InventoryItem` and `Offer` payloads;
`FIXED_PRICE`, qty 1, `imageUrls` from R2), `ebay/inventory.py` / `offers.py` bulk calls, `ebay/publisher.py`
(estimate → R2 → 3 chunked stages → per-item ledger → DB writes), publish endpoints + retry-failed,
settings/storage test, `PublishPage`.
**Definition of Done:** `dry_run` on 30 approved products reports **exactly 6** eBay calls (3 stages × ⌈30/25⌉ = 2) with
`estimated == actual` and **0** network calls; live sandbox run on 3 products sets `ebay_offer_id`, `ebay_listing_id`,
`published_at`, `status=PUBLISHED`; one deliberately invalid item yields a per-item 400 in the bulk body → only that product
becomes `PUBLISH_FAILED` with the eBay error preserved, the rest publish; `retry-failed` re-attempts failures only;
re-running skips `PUBLISHED` products; photos upload once (second run = 0 R2 PUTs); a product with an empty `storage_bin`
publishes normally.
**External calls:** `3·⌈N/25⌉` eBay + `N·images` R2 PUTs.

### Phase 2 preview (not built in Phase 1)
Webhook receiver implementing eBay's challenge/verification, `ebay_notifications` dedupe by `notification_id`, handlers that
move `product_listings` / `products` status on sold/ended/suspended and append `product_status_history`, plus an
**Active Listings Dashboard** reading `products` + `product_listings` — **zero outbound polling calls**.

---

## 8. Testing Strategy
- `pytest` + `TestClient` / `httpx.AsyncClient`; temp-file SQLite per test module; `factories.py` builders.
- **No network in tests:** `VISION_PROVIDER=fake`, `LocalFakeStorage`, recorded eBay bulk JSON in `fixtures/`.
- Golden fixtures: 8 JPEGs in **label-first order** (QR-label-1, 3 photos, QR-label-2, 3 photos) generated from Step 2 output;
  `ai_response_ok.json`, `ai_response_bad.json`, `ebay_bulk_inventory_ok.json`, `ebay_bulk_offers_partial_error.json`.
- Unit: sequence allocation (threaded), QR encode/decode round-trip, PDF page/label geometry per preset, chunker math,
  mapper (product → inventory/offer payloads), approval-rules matrix (including **no-bin** and **bin-after-publish** cases).
- Integration: ingest idempotency + label-first grouping, publish dry-run ledger, API contract (status codes/shapes).
- Manual smoke checklist per step, recorded in `README.md`.

---

## 9. Risks & Mitigations

| Risk | Mitigation |
|---|---|
| Glossy / partial / angled QR label fails to decode | ECC level **H**, 25 mm print size, adaptive-threshold + upscale preprocess pass, `zxing` primary with `pyzbar` fallback, and the SKU string printed under every QR as a manual fallback. |
| **Shooting order (label FIRST).** Residual risk: item *detail* photos taken before that item's QR label would attach to the *previous* product. | The documented workflow is explicit and enforced by convention (**§11**): the QR label is the first frame of every item. Automated guards: ingest logs a warning when a product's trailing photos have timestamps far from its label photo, the review UI lets you exclude stray photos, and the orphan tray lets you re-assign early photos (`POST /ingest/orphans/{photo_id}/assign`). |
| Configured model id (`gemini-3.5-flash-lite`) not enabled for the API key | `GEMINI_MODEL` is configurable in three places (env → `app_settings.vision.defaults` → `prompt_templates.model`); `GEMINI_VALIDATE_MODEL_ON_STARTUP=true` does one cheap metadata check and surfaces a clear error in `/api/v1/ebay/auth/status`-adjacent settings UI instead of failing mid-batch; `VISION_PROVIDER=fake` keeps development unblocked. |
| Gemini cost / latency / rate limits | ≤ 8 downscaled images (1024 px), `input_hash` cache (D13), per-batch soft budget `GEMINI_DAILY_CALL_BUDGET`, bulk jobs capped at 20 products. |
| Hallucinated category / aspects → eBay 400s | Validate against `ebay_categories` + `ebay_category_aspects`; approval blocks unknown `category_id`; UI category picker over the cache. |
| Partial bulk failures silently lost | Per-item status/messages persisted in `publish_items.ebay_errors`; `retry-failed` run; ledger asserts `estimated == actual` calls. |
| SQLite lock contention (watcher + HTTP) | WAL mode, single-flight ingest lock, short transactions, explicit checkpoints. |
| Duplicate photos re-synced by Syncthing | `UNIQUE(sha256)` dedupe; reruns are idempotent. |
| Disk growth | Originals stay in `processed/`; `data/derived/ai` is prunable; only thumbnails under `derived/thumbs`. |
| No authentication | Bind `127.0.0.1`, CORS restricted to the Vite origin; explicitly out of scope for Phase 1 (D14). |
| Business policies renamed/replaced on eBay | Cached IDs go stale → surface `fetched_at` staleness in Settings and offer a one-click `POST /ebay/sync/policies` re-sync; publish failures for unknown policy IDs map to a dedicated error code. |

---

## 10. Locked Configuration Decisions (v1)

> Former "Open Questions" — all seven are now decided. Anything still env/configurable is flagged **[configurable]**.

### 10.1 Marketplace & currency
`EBAY_MARKETPLACE_ID` **[configurable]**, shipped as **`EBAY_US`**; `EBAY_DEFAULT_CURRENCY` **[configurable]**, shipped as **`USD`**.
Switching to `EBAY_GB` / `GBP` is an `.env` + `POST /sync/categories` change only — no code change. `products.currency`,
`app_settings.ebay.marketplace`, and the mapper all read from config.

### 10.2 Listing format & condition
- **`FIXED_PRICE` only** (`EBAY_LISTING_FORMAT=fixed_price`, `ListingFormat.FIXED_PRICE`); auctions are out of scope.
- Quantity fixed at **1** per SKU (unique physical item); column retained for the future.
- **Condition is a policy, then a review-UI choice**: the seller's notes are the only source that can set a new
  tier (`NEW` / `NEW_OTHER`); with no condition in the notes the draft gets `EBAY_DEFAULT_CONDITION=USED_EXCELLENT`
  (eBay's plain "Used", id 3000) and the reviewer can override it in the review UI. The per-category condition
  list is validated against the cached taxonomy where available.

### 10.3 Business policies
Policies are **assumed to already exist** on the eBay account. They are **fetched once and cached** via
`POST /api/v1/ebay/sync/policies` (3 calls) → `ebay_policies`; ids resolve from `app_settings.ebay.default_policies` or env.
Phase 1 **never creates or edits** policies. `merchant_location_key` comes from `EBAY_MERCHANT_LOCATION_KEY`.

### 10.4 Category cache
`POST /api/v1/ebay/sync/categories` syncs the **full category tree in 1 call** → `ebay_categories` (searchable picker).
Aspects are fetched **on demand per category** (`POST /sync/aspects`, ≤ 10 category ids per call) → `ebay_category_aspects`,
and cached until re-synced.

### 10.5 Label layouts (`label_service.LAYOUT_PRESETS`)
| Preset key | Page | Grid | Cell | Notes |
|---|---|---|---|---|
| `avery_5160` **(default)** | Letter 8.5×11 in | 3 × 10 | 2.625×1.0 in | Standard address labels; QR + SKU text |
| `avery_5163` | Letter | 2 × 5 | 4.0×2.0 in | Large, scan-friendly labels |
| `letter_grid_3x10` | Letter | 3 × 10 | configurable | Generic sheet with hairline cut marks |
| `a4_grid_3x8` | A4 210×297 mm | 3 × 8 | 63.5×37.1 mm | A4 stock |
| `a4_grid_4x10` | A4 | 4 × 10 | 48.3×25.4 mm | Dense A4 sheet |

Preset is stored per batch (`sku_batches.layout`) and defaulted by `LABEL_LAYOUT` **[configurable]**; `qr_size_mm` and
`include_text` are per-batch overrides.

### 10.6 Description / SEO rules
`app_settings.listing.seo_rules` is a **structured JSON config** (shape seeded in §3.3). Phase 1 Step 4 renders it directly
into the prompt — e.g. `title_max_chars`, `title_case`, `no_all_caps`, `no_keyword_stuffing`, `banned_phrases`,
`description_sections[]` + their order, `description_format` (`plain_text` | `markdown` | `html`), `required_specifics[]`,
`max_specifics`. **The owner supplies the exact constraints during Step 4**; changing them requires no code change and no
migration, and `POST /api/v1/ai/preview-prompt` shows the resulting prompt immediately.

### 10.7 Still configurable (not locked)
`GEMINI_MODEL` / `VISION_PROVIDER`, chunk size (≤ 25), retry/backoff, image dimension caps, QR decoder, SKU prefix/padding,
label preset, R2 key prefix, and the daily AI call budget.

---

## 11. README Notes — Required Content (incl. shooting workflow)

The `README.md` written in Step 1 must contain these sections; the shooting order is non-negotiable and also surfaced
inline on the `/ingest` page.

### 11.1 Phone → inbox setup (Syncthing)
1. Install Syncthing on the machine and on the Pixel; pair the devices.
2. Share a phone folder **Send Only** → machine folder `data/inbox` **Receive Only**.
3. Set the phone camera/sync folder so photos of labels + items land in that shared folder.

### 11.2 Shooting workflow — **QR LABEL FIRST**
> **Rule: the QR label is photographed FIRST for each product.** A QR-label photo *closes* the previous product and
> *opens* a new one for that SKU; every photo after it belongs to that new product until the next QR label photo.

1. Print a label sheet (`/labels`) and stick one QR label on each item **before** photographing anything.
2. Put the item with its label on the table and **photograph the QR label first** (`QR label` is frame #1).
3. Photograph that item's detail photos (front, back, tags, flaws, measurements…).
4. Move to the **next** item, place it down, and **photograph its QR label first** again, then its details.
5. Never start an item's detail photos before shooting its QR label — they would be grouped with the previous product.

**If you slip up:** exclude the stray photo in the review UI (`POST /products/{id}/photos/{photo_id}/exclude`), or
re-assign photos that arrived before the first label from the orphan tray on `/ingest`.

### 11.3 Quickstart
`cp .env.example backend/.env` → `make migrate` → `make api` → `make web`; open `http://127.0.0.1:5173`.
Manual smoke checklist per build step (from §7 Definition of Done).

### 11.4 Limits worth remembering
≤ 25 items per eBay bulk call (chunking is automatic), ≤ 12 images per listing, listings are **fixed-price, qty 1**,
category from the cached tree, `storage_bin` optional and local-only (never sent to eBay).

---

## 12. Approval Gate

**Phase 1 plan v1.1 is complete.** Deliverables in this file: directory/file structure (§1–§2), full SQLite schema (§3),
FastAPI endpoint list (§4), 6-step sequential build order (§7), `.env.example` (§6), and locked configuration (§10).

**No application code is written until the owner confirms.** On confirmation, Step 1 (Foundation & Skeleton) begins exactly
as specified in §7 — backend scaffold + all models + initial Alembic migration + seed data, and the frontend Vite shell.
