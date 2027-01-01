/**
 * Mirrors the Pydantic schemas in `backend/app/schemas/`.
 * Keep in sync by hand — Phase 1 intentionally has no shared codegen (PLAN.md D1).
 */

export type HealthStatus = "ok" | "degraded";

export interface DatabaseHealth {
  ok: boolean;
  dialect: string;
  error: string | null;
}

export interface DataDirsHealth {
  ok: boolean;
  missing: string[];
}

export interface HealthResponse {
  status: HealthStatus;
  service: string;
  version: string;
  environment: string;
  timestamp: string;
  database: DatabaseHealth;
  data_dirs: DataDirsHealth;
}

export interface SkuDefaults {
  prefix: string;
  padding: number;
  separator: string;
}

export interface ConfigFeatures {
  gemini_configured: boolean;
  ebay_configured: boolean;
  r2_configured: boolean;
  watcher_enabled: boolean;
  /** Xero app credentials present (the link stays dormant until connected and pushed). */
  xero_configured: boolean;
}

export interface ConfigPaths {
  inbox: string;
  processed: string;
  derived_ai: string;
  labels: string;
}

export interface AppConfigResponse {
  app_env: string;
  version: string;
  marketplace_id: string;
  category_tree_id: string;
  currency: string;
  listing_format: string;
  default_condition: string;
  bulk_chunk_size: number;
  vision_provider: string;
  vision_model: string;
  label_layout: string;
  sku_defaults: SkuDefaults;
  features: ConfigFeatures;
  paths: ConfigPaths;
  cors_origins: string[];
}

export interface StatsResponse {
  total_products: number;
  total_skus: number;
  total_photos: number;
  products_by_status: Record<string, number>;
  pending_review: number;
  approved_not_published: number;
  /** Photos with no product — arrivals that missed their QR label. */
  orphan_photos: number;
}

export interface ApiErrorPayload {
  code: string;
  message: string;
  details: Record<string, unknown>;
}

export interface ApiErrorEnvelope {
  error: ApiErrorPayload;
}

/** Product lifecycle states (mirrors `app.db.enums.ProductStatus`). */
export const PRODUCT_STATUSES = [
  "DRAFT",
  "APPROVED",
  "PUBLISHING",
  "PUBLISH_FAILED",
  "PUBLISHED",
  "SOLD",
  "ENDED",
  "ARCHIVED",
] as const;

export type ProductStatus = (typeof PRODUCT_STATUSES)[number];

/** SKU lifecycle (mirrors `app.db.enums.SkuStatus`). */
export const SKU_STATUSES = ["GENERATED", "ASSIGNED", "VOID"] as const;

export type SkuStatus = (typeof SKU_STATUSES)[number];

export interface Sku {
  id: number;
  code: string;
  prefix: string;
  sequence_number: number;
  status: SkuStatus;
  batch_id: number | null;
  created_at: string;
  assigned_at: string | null;
  voided_at: string | null;
}

export interface SkuProductSummary {
  id: number;
  status: ProductStatus;
  title: string | null;
  storage_bin: string | null;
}

export interface SkuDetail extends Sku {
  product: SkuProductSummary | null;
}

export interface LayoutPresetInfo {
  key: string;
  name: string;
  description: string;
  page: string;
  page_width_mm: number;
  page_height_mm: number;
  columns: number;
  rows: number;
  per_page: number;
  cell_width_mm: number;
  cell_height_mm: number;
  is_default: boolean;
}

export interface LayoutsResponse {
  default: string;
  items: LayoutPresetInfo[];
}

export interface SkuBatch {
  id: number;
  label: string | null;
  prefix: string;
  separator: string;
  start_number: number;
  count: number;
  padding: number;
  layout: string;
  layout_name: string;
  qr_size_mm: number;
  include_text: boolean;
  created_at: string;
  first_code: string;
  last_code: string;
  generated: number;
  assigned: number;
  voided: number;
  page_count: number;
  pdf_path: string | null;
  pdf_available: boolean;
}

export interface SkuBatchDetail extends SkuBatch {
  skus: Sku[];
}

export interface Paginated<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
}

export type SkuBatchPage = Paginated<SkuBatch>;
export type SkuPage = Paginated<Sku>;

export interface SkuBatchCreatePayload {
  count: number;
  prefix?: string;
  separator?: string;
  padding?: number;
  layout?: string;
  qr_size_mm?: number;
  include_text: boolean;
  label?: string;
}

/** One code to print on demand, and how many copies of it (1–50). */
export interface SkuLabelItem {
  sku_code: string;
  copies?: number;
}

/**
 * Body for `POST /api/v1/skus/labels.pdf`: existing codes only, in sheet order.
 *
 * A code may appear once — repeat it with `copies`; the API rejects a duplicate with `422`.
 * Caps: 200 SKUs, 50 copies each, 500 labels per PDF.
 */
export interface SkuLabelPrintPayload {
  items: SkuLabelItem[];
  /** Layout preset key; omitted uses the `label_layout` setting. */
  layout?: string | null;
  /** QR size in mm (10–60); omitted uses the `label_qr_size_mm` setting. */
  qr_size_mm?: number | null;
  include_text?: boolean;
}

export interface SkuBatchVoidResult {
  batch_id: number;
  count: number;
  voided: string[];
}

/** Photo lifecycle (mirrors `app.db.enums.PhotoStatus`). */
export const PHOTO_STATUSES = [
  "ORPHAN",
  "INGESTED",
  "EXCLUDED",
  "UPLOADED",
  "UPLOAD_FAILED",
] as const;

export type PhotoStatus = (typeof PHOTO_STATUSES)[number];

/** Where `captured_at` came from (mirrors `app.db.enums.CapturedAtSource`). */
export const CAPTURED_AT_SOURCES = ["EXIF", "FILENAME", "MTIME"] as const;

export type CapturedAtSource = (typeof CAPTURED_AT_SOURCES)[number];

/** What kicked off an ingestion run (mirrors `app.db.enums.IngestionTrigger`). */
export const INGESTION_TRIGGERS = ["WATCH", "STARTUP", "MANUAL"] as const;

export type IngestionTrigger = (typeof INGESTION_TRIGGERS)[number];

/** Run lifecycle (mirrors `app.db.enums.IngestionStatus`). */
export const INGESTION_STATUSES = [
  "RUNNING",
  "COMPLETED",
  "COMPLETED_WITH_ERRORS",
  "FAILED",
] as const;

export type IngestionStatus = (typeof INGESTION_STATUSES)[number];

export interface Photo {
  id: number;
  product_id: number | null;
  status: PhotoStatus;
  filename: string;
  stored_path: string;
  /** Server-relative URLs (`/api/v1/media/photos/{id}?size=…`, `&v={revision}` once edited). */
  thumbnail_url: string;
  image_url: string;
  width: number | null;
  height: number | null;
  file_size_bytes: number;
  captured_at: string | null;
  captured_at_source: CapturedAtSource | null;
  sort_index: number;
  is_primary: boolean;
  is_qr_boundary: boolean;
  qr_code: string | null;
  /** Bumped on every rotate/crop; part of the media URL cache-buster. */
  revision: number;
  ingested_at: string;
  updated_at: string | null;
  r2_url: string | null;
}

/** The counters shown on every run row. */
export interface IngestionCounts {
  files_seen: number;
  files_processed: number;
  photos_linked: number;
  photos_orphaned: number;
  products_created: number;
  duplicates_skipped: number;
  error_count: number;
}

/** One line of the per-file audit trail (`action` is `ingested`/`orphan`/`duplicate`/`error`). */
export interface IngestionDetailItem {
  file: string;
  action: string;
  captured_at?: string | null;
  captured_at_source?: CapturedAtSource | null;
  qr_code?: string | null;
  message?: string | null;
  photo_id?: number | null;
  product_id?: number | null;
  sort_index?: number | null;
  status?: PhotoStatus | null;
  is_primary?: boolean | null;
}

export interface IngestionDetails {
  items: IngestionDetailItem[];
}

export interface IngestionRun extends IngestionCounts {
  id: number;
  trigger: IngestionTrigger;
  status: IngestionStatus;
  started_at: string;
  finished_at: string | null;
  last_error: string | null;
  details: IngestionDetails | null;
}

export type IngestionRunPage = Paginated<IngestionRun>;

/** Result of a manual scan; `run_id` is `null` for a dry run. */
export interface ScanResponse {
  run_id: number | null;
  trigger: IngestionTrigger;
  status: IngestionStatus;
  dry_run: boolean;
  started_at: string;
  finished_at: string;
  counts: IngestionCounts;
  details: IngestionDetailItem[];
}

export interface WatcherStatus {
  running: boolean;
  inbox_dir: string;
  debounce_seconds: number;
  pending_events: number;
  scanning: boolean;
  scans_completed: number;
  started_at: string | null;
  last_event_at: string | null;
  last_scan_at: string | null;
  last_error: string | null;
}

export interface IngestStatusResponse {
  inbox_dir: string;
  inbox_files: number;
  scanning: boolean;
  orphan_count: number;
  watcher: WatcherStatus;
  latest_run: IngestionRun | null;
}

export interface OrphanListResponse {
  items: Photo[];
  total: number;
}

/** Attach an orphan by `sku_code` (a `GENERATED` code creates the product) or `product_id`. */
export interface OrphanAssignRequest {
  sku_code?: string;
  product_id?: number;
}

export interface OrphanAssignResponse {
  photo: Photo;
  product_id: number;
  sku_code: string;
  is_primary: boolean;
  product_created: boolean;
}

/** Result of deleting one, some or every parked orphan (row plus its local files). */
export interface OrphanDeleteResponse {
  deleted_ids: number[];
  deleted_count: number;
  remaining_count: number;
}

/**
 * One audit line of a run with its duplicate matched against `photos` live
 * (`GET /api/v1/ingest/runs/{id}/files`).
 *
 * The stored trail never names the row a duplicate collided with (older runs carry only the
 * inbox filename), so every `matched_*` field is computed by the server at read time. The
 * `can_allow_orphan` / `requires_archive_confirmation` / `reason` trio is what the Files view
 * uses to render — and disable — the "Allow to orphans" button.
 */
export interface IngestionRunFile {
  index: number;
  file: string;
  action: string;
  message: string | null;
  captured_at: string | null;
  captured_at_source: CapturedAtSource | null;
  qr_code: string | null;
  photo_id: number | null;
  product_id: number | null;
  sort_index: number | null;
  status: PhotoStatus | null;

  sha256: string | null;
  matched_photo_id: number | null;
  matched_thumbnail_url: string | null;
  matched_image_url: string | null;
  matched_product_id: number | null;
  matched_sku_code: string | null;
  matched_photo_status: PhotoStatus | null;
  matched_product_status: ProductStatus | null;
  /** `SKU-0075 · EXCLUDED · DRAFT` — what the duplicate collides with, at a glance. */
  matched_label: string | null;
  /** `photo 3 of 4` while it is still one of the product's listing photos. */
  matched_slot: string | null;
  /** Where a move would take the bytes from. */
  source: "archive" | "inbox" | "missing" | null;
  already_orphaned: boolean;
  can_allow_orphan: boolean;
  requires_archive_confirmation: boolean;
  reason: string | null;
}

export interface IngestionRunFilesResponse {
  run_id: number;
  items: IngestionRunFile[];
}

/** Result of parking a duplicate in the orphan tray (`POST .../allow-orphan`). */
export interface AllowOrphanResponse {
  run_id: number;
  file_index: number;
  file: string;
  photo: Photo;
  previous_photo_status: PhotoStatus;
  previous_product_id: number | null;
  previous_sku_code: string | null;
  previous_product_status: ProductStatus | null;
  detached: boolean;
  already_orphaned: boolean;
  sourced_from: string;
  product_photo_count: number;
  product_unapproved: boolean;
  orphan_count: number;
}

/* ------------------------------------------------------------------------- */
/* Review queue (Step 5) — mirrors app/schemas/product.py                      */
/* ------------------------------------------------------------------------- */

/** Every `products` column, as `GET /api/v1/products/{id}` returns it. */
/** One runner-up category suggestion from the last AI grounding pass (a review chip). */
export interface CategoryCandidate {
  category_id: string;
  category_name: string;
  category_path: string;
  relevancy: number | null;
  /** `false` for a parent category: rendered disabled and never auto-picked. */
  selectable: boolean;
  source: string;
}

export interface Product {
  id: number;
  sku_id: number;
  sku_code: string;
  status: ProductStatus;

  title: string | null;
  description: string | null;
  brand: string | null;
  product_code: string | null;

  category_id: string | null;
  category_name: string | null;
  category_path: string | null;
  /** Who picked the category: `"manual"` or `"ai"` (`null` on pre-0010 rows). */
  category_source: "manual" | "ai" | null;
  /** The 3–5 eBay suggestions behind the current category (runner-up chips). */
  category_candidates: CategoryCandidate[];
  item_specifics: Record<string, unknown>;

  condition_code: string | null;
  condition_description: string | null;
  price_cents: number | null;
  /** COGS and the owner's postage estimate (local only; `null` is "not known yet"). */
  cost_cents: number | null;
  postage_cost_cents: number | null;
  /**
   * Promoted Listings Standard ad rate override (percent). `null` inherits the account default,
   * `0` opts the item out and `2.0–100.0` promotes at that rate. Saved locally (0 eBay calls).
   */
  ad_rate_pct: number | null;
  /**
   * VAT treatment printed on a Vinted invoice for this product (`null` = inherit the
   * zero-rated catalog list, then the standard rate). Local only, never sent to eBay.
   */
  vat_treatment: VintedVatTreatment | null;
  currency: string;
  quantity: number;

  storage_bin: string | null;
  /**
   * Postage: the parcel class this item ships under, and the raw policy id when one was pinned
   * (`PATCH /products/{id}`). Both `null` means "inherit the account default postage".
   */
  postage_preset: string | null;
  fulfillment_policy_id: string | null;
  ebay_offer_id: string | null;
  ebay_listing_id: string | null;
  ebay_marketplace_id: string | null;

  published_at: string | null;
  sold_at: string | null;
  ended_at: string | null;
  last_ebay_sync_at: string | null;
  ai_generated_at: string | null;
  archived_at: string | null;

  notes: string | null;
  created_at: string;
  updated_at: string;
}

/** One row of the queue/table (`ProductListItem`). */
export interface ProductListItem {
  id: number;
  sku_id: number;
  sku_code: string;
  status: ProductStatus;
  title: string | null;
  brand: string | null;
  product_code: string | null;
  category_id: string | null;
  category_name: string | null;
  condition_code: string | null;
  price_cents: number | null;
  currency: string;
  storage_bin: string | null;
  photo_count: number;
  active_photo_count: number;
  primary_photo_id: number | null;
  /**
   * Cache key of the primary photo's thumbnail (`{revision}-{sha256[:12]}`). Photo ids are
   * recycled after a draft is deleted, so the id alone cannot key the browser cache.
   */
  primary_photo_version: string | null;
  ai_generated_at: string | null;
  /** `true` when the seller left "Notes for AI" on the draft (the full text is on the detail). */
  has_notes: boolean;
  created_at: string;
  updated_at: string;
}

export type ProductPage = Paginated<ProductListItem>;

/** The fields `PATCH /products/{id}` accepts. Every key is optional. */
export interface ProductUpdatePayload {
  title?: string | null;
  description?: string | null;
  brand?: string | null;
  product_code?: string | null;
  category_id?: string | null;
  category_name?: string | null;
  category_path?: string | null;
  item_specifics?: Record<string, string> | null;
  condition_code?: string | null;
  condition_description?: string | null;
  price_cents?: number | null;
  /** What the item cost to acquire; `null` clears it back to "unknown". */
  cost_cents?: number | null;
  /** The owner's outbound postage estimate; `null` inherits the parcel class's default. */
  postage_cost_cents?: number | null;
  /** Promoted Listings ad rate override (percent); `null` inherits the account default. */
  ad_rate_pct?: number | null;
  /** VAT treatment for the Vinted invoice; `null` clears it back to "inherit". */
  vat_treatment?: VintedVatTreatment | null;
  currency?: string;
  quantity?: number;
  storage_bin?: string | null;
  /** Parcel class from `ebay.postage_presets`; `null` clears it back to the account default. */
  postage_preset?: string | null;
  /** Raw policy id — the escape hatch that beats the preset on this item only. */
  fulfillment_policy_id?: string | null;
  notes?: string | null;
}

/** Body for `POST /products/bins/assign`: bulk put-away (local only, 0 eBay calls). */
export interface BinAssignPayload {
  product_ids: number[];
  /** Send `null` to clear; the key is required so an omission can never clear by accident. */
  storage_bin: string | null;
}

export interface BinAssignResponse {
  /** Canonical bin the products now hold (`null` = cleared). */
  storage_bin: string | null;
  updated_ids: number[];
  /** Ids that already held that canonical bin and kept their timestamp. */
  unchanged_ids: number[];
}

/* --- Batch review actions ------------------------------------------------- */

export type BatchOutcomeStatus = "SUCCEEDED" | "SKIPPED" | "FAILED";

/** What one batch action did to one product — never left implicit. */
export interface BatchItemResult {
  product_id: number;
  sku_code: string | null;
  outcome: BatchOutcomeStatus;
  code: string | null;
  message: string | null;
  /** Approval validation messages keyed by the product field they belong to. */
  fields: Record<string, string> | null;
}

/** The per-SKU ledger returned by `POST /products/postage-preset/assign` and `/approve-batch`. */
export interface BatchActionResponse {
  action: string;
  total: number;
  succeeded: number;
  skipped: number;
  failed: number;
  results: BatchItemResult[];
}

/** Body for `POST /products/postage-preset/assign`: batch parcel class (0 eBay calls). */
export interface PostagePresetAssignPayload {
  product_ids: number[];
  /** Send `null` to clear back to the account default; the key is required. */
  postage_preset: string | null;
}

/** Body for `POST /products/ad-rate/assign`: batch Promoted Listings ad rate (0 eBay calls). */
export interface AdRateAssignPayload {
  product_ids: number[];
  /** `null` clears back to the account default, `0` opts out, `2.0–100.0` promotes at that rate. */
  ad_rate_pct: number | null;
}

export type AiGenerationStatus = "PENDING" | "RUNNING" | "SUCCESS" | "ERROR";
export type AiTrigger = "PIPELINE" | "MANUAL" | "BULK" | "RETRY";

/**
 * Facts a grounded web lookup verified against the printed model/FCC code (prompt v5).
 *
 * Only present when the lookup matched one of the codes read off the label: `null` means the
 * draft rests on the photos and the notes alone, and the generation's warnings say why.
 */
export interface ResolvedFacts {
  matched: boolean;
  /** The code that matched — the model number, or the FCC ID after an OCR slip. */
  matched_code: string | null;
  product_name: string | null;
  brand: string | null;
  generation: string | null;
  mpn: string | null;
  specs: Record<string, string>;
  /** The pages the match rests on (http/https only). */
  sources: string[];
  confidence: number;
  queried_codes: string[];
  /** `true` when these facts describe a pack (a multipack, kit or bundle), not one unit. */
  is_multipack?: boolean;
  /** The units the pack holds, one entry per distinct code, with its physical count. */
  items?: ResolvedFactItem[];
  /** Total physical units the photos showed (`null` when the pack was never counted). */
  pack_quantity?: number | null;
}

/** One unit type inside a verified pack, e.g. `2 x PG-545XL` (black). */
export interface ResolvedFactItem {
  code: string;
  quantity: number;
  product_name?: string | null;
  mpn?: string | null;
  colour?: string | null;
  variant?: string | null;
}

/** The newest generation attached to `ProductDetail`. */
export interface AiGenerationSummary {
  id: number;
  status: AiGenerationStatus;
  triggered_by: AiTrigger;
  provider: string;
  model: string;
  prompt_version: string | null;
  latency_ms: number | null;
  /** Verified facts the draft was written from (`null` when nothing was verified). */
  resolved_facts?: ResolvedFacts | null;
  error_code: string | null;
  error_message: string | null;
  created_at: string;
}

/** A full `ai_generations` row (`GET /products/{id}/generations`). */
export interface AiGeneration extends AiGenerationSummary {
  product_id: number;
  photo_count: number;
  photo_ids: number[] | null;
  input_hash: string;
  result: {
    title?: string;
    description?: string;
    brand?: string | null;
    item_specifics?: Record<string, string>;
    [key: string]: unknown;
  } | null;
  raw_response: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
}

export interface ProductDetail extends Product {
  photos: Photo[];
  excluded_photos: Photo[];
  latest_generation: AiGenerationSummary | null;
  photo_count: number;
  active_photo_count: number;
}

export interface ProductPhotosResponse {
  product_id: number;
  photos: Photo[];
  excluded_photos: Photo[];
}

export interface PhotoMutationResponse extends ProductPhotosResponse {
  photo: Photo;
  promoted_photo_id: number | null;
  /** True when removing the last photo sent an APPROVED product back to DRAFT. */
  unapproved: boolean;
}

export interface PhotoDeleteResponse extends ProductPhotosResponse {
  deleted_photo_id: number;
  unapproved: boolean;
}

/** Clockwise rotation accepted by the rotate endpoint. */
export type PhotoRotateDegrees = 90 | 180 | 270 | -90;

/** Crop box in pixels of the current processed image (origin top-left). */
export interface PhotoCropBox {
  x: number;
  y: number;
  width: number;
  height: number;
}

export type StatusActor = "SYSTEM" | "USER" | "EBAY" | "AI";

export interface StatusHistoryEntry {
  id: number;
  product_id: number;
  from_status: ProductStatus | null;
  to_status: ProductStatus;
  reason: string | null;
  actor: StatusActor;
  created_at: string;
}

export interface ProductActionResponse {
  product: Product;
  history: StatusHistoryEntry;
}

/**
 * `DELETE /products/{id}` — a draft hard-deleted and its label set free.
 *
 * `photos_cleaned` counts the photos whose archive copy, thumbnail and vision copy were
 * unlinked from disk after the commit (best effort); `vinted_listings_deleted` counts the
 * purely local Vinted drafts that went with the product.
 */
export interface ProductDeleteResponse {
  product_id: number;
  sku_code: string;
  /** True when the SKU is back to GENERATED, so the printed label can be scanned again. */
  sku_freed: boolean;
  deleted_photos: number;
  photos_cleaned: number;
  vinted_listings_deleted: number;
}

export interface ReviewQueueCounts {
  draft_count: number;
  draft_missing_ai_count: number;
  approved_count: number;
}

/**
 * `GET /products/missing-ai/ids` — every DRAFT product still without AI copy, across all
 * pages and ignoring the queue's search/bin filters (the bulk-generate selection).
 */
export interface MissingAiIdsResponse {
  product_ids: number[];
  total: number;
  /** Labels for the batch result panel without another round trip per product. */
  sku_by_id: Record<number, string>;
}

export interface ReviewQueueResponse {
  items: ProductListItem[];
  total: number;
  page: number;
  page_size: number;
  counts: ReviewQueueCounts;
}

/** `POST /products/{id}/generate` — `succeeded=false` still carries the failed attempt. */
export interface GenerateResponse {
  generation: AiGeneration;
  product: Product;
  cached: boolean;
  provider_calls: number;
  succeeded: boolean;
  /** Verified facts the draft was written from (`null` when nothing was verified). */
  resolved_facts?: ResolvedFacts | null;
  /** Non-fatal problems (eBay unreachable, no printed code, lookup unmatched, …). */
  warnings: string[];
}

/** Result of `POST /products/{id}/category` (chip swap / manual leaf set). */
export interface ProductCategoryResponse {
  product: Product;
  warnings: string[];
}

export type AiJobStatus = "PENDING" | "RUNNING" | "DONE" | "FAILED";
export type AiJobItemStatus = "PENDING" | "RUNNING" | "SUCCESS" | "CACHED" | "ERROR";

export interface AiJobItem {
  product_id: number;
  status: AiJobItemStatus;
  generation_id: number | null;
  error_code: string | null;
  error_message: string | null;
}

/** Bulk generation job (`POST/GET /api/v1/ai/jobs`). */
export interface AiJob {
  id: string;
  status: AiJobStatus;
  force: boolean;
  product_count: number;
  completed: number;
  succeeded: number;
  failed: number;
  provider_calls: number;
  error_code: string | null;
  error_message: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  items: AiJobItem[];
}

/* ------------------------------------------------------------------------- *
 * Module 5 — publishing (PLAN.md §4.6 / §4.7 / §4.8)
 * ------------------------------------------------------------------------- */

export type PublishRunMode = "DRY_RUN" | "LIVE";
export type PublishRunStatus =
  | "PENDING"
  | "RUNNING"
  | "COMPLETED"
  | "COMPLETED_WITH_ERRORS"
  | "FAILED"
  | "CANCELLED";
export type PublishStage = "IMAGE_UPLOAD" | "INVENTORY_ITEM" | "OFFER" | "PUBLISH" | "DONE";
export type PublishItemStatus = "PENDING" | "RUNNING" | "SUCCESS" | "FAILED" | "SKIPPED";

/** How a run picks its products. */
export interface PublishTarget {
  product_ids?: number[];
  all_approved?: boolean;
}

/** A named product the backend will not publish, and why. */
export interface SkippedProduct {
  product_id: number;
  sku_code: string;
  reason: string;
}

/** `POST /publish/estimate` — the call-efficiency banner. */
export interface PublishEstimate {
  items: number;
  image_uploads: number;
  inventory_calls: number;
  offer_calls: number;
  publish_calls: number;
  /** Promoted Listings ad chunks; `0` unless a campaign is linked and items carry a rate. */
  ad_calls: number;
  total_ebay_calls: number;
  chunk_size: number;
  product_ids: number[];
  skipped: SkippedProduct[];
}

/** Where the click came from; stored in `request_filter.trigger` for the run ledger. */
export type PublishTrigger = "UI" | "REVIEW_BATCH";

/** `POST /publish/run`. `wait` blocks server-side (used by scripts and tests). */
export interface PublishRunRequest extends PublishTarget {
  dry_run?: boolean;
  wait?: boolean;
  trigger?: PublishTrigger;
}

/** One eBay `errors[]` entry, stored verbatim from the bulk response body. */
export interface PublishItemError {
  code?: string | number;
  errorId?: number;
  message?: string;
  longMessage?: string;
  domain?: string;
  details?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface PublishItem {
  id: number;
  run_id: number;
  product_id: number;
  sku_code: string | null;
  product_title: string | null;
  stage: PublishStage;
  status: PublishItemStatus;
  ebay_http_status: number | null;
  ebay_errors: PublishItemError[] | null;
  offer_id: string | null;
  listing_id: string | null;
  attempts: number;
  started_at: string | null;
  finished_at: string | null;
}

export interface PublishRunCounts {
  total: number;
  succeeded: number;
  failed: number;
  skipped: number;
  pending: number;
}

/** The call-efficiency ledger: `estimated_ebay_calls` should equal `actual_ebay_calls`. */
export interface PublishRun {
  id: number;
  mode: PublishRunMode;
  status: PublishRunStatus;
  requested_product_count: number;
  chunk_size: number;
  estimated_ebay_calls: number;
  actual_ebay_calls: number;
  request_filter: Record<string, unknown> | null;
  started_at: string | null;
  finished_at: string | null;
  error_summary: string | null;
  /** Non-fatal Promoted Listings stage verdict: status, campaign id, promoted/failed counts. */
  ad_summary: Record<string, unknown> | null;
  created_at: string;
  counts: PublishRunCounts;
}

export interface PublishRunDetail extends PublishRun {
  items: PublishItem[];
}

export interface PublishRunPage {
  items: PublishRun[];
  total: number;
  page: number;
  page_size: number;
}

/* --- eBay cache & auth ---------------------------------------------------- */

export interface CacheStatus {
  items: number;
  fetched_at: string | null;
}

export interface CategoryCacheStatus extends CacheStatus {
  tree_id: string | null;
}

export interface EbayAuthStatus {
  configured: boolean;
  environment: string;
  marketplace_id: string;
  content_language: string;
  api_base_url: string;
  token_present: boolean;
  token_expires_at: string | null;
  token_seconds_remaining: number | null;
  policy_cache: CacheStatus;
  category_cache: CategoryCacheStatus;
  /** Whether the refresh token carries `sell.marketing`; `null` until a token exchange ran. */
  marketing_scope: boolean | null;
  /** `true` once an exchange proved the marketing scope is missing (re-auth needed). */
  marketing_reauth_required: boolean;
  /** Whether the refresh token carries `sell.finances`; `null` until a token exchange ran. */
  finances_scope: boolean | null;
  /** `true` once an exchange proved the finances scope is missing (re-auth needed). */
  finances_reauth_required: boolean;
  /** `true` when EBAY_SIGNING_JWE + EBAY_SIGNING_PRIVATE_KEY are both configured. */
  finances_signing_key_configured: boolean;
}

export interface EbayTokenRefresh {
  token_present: boolean;
  expires_at: string | null;
  seconds_remaining: number | null;
  environment: string;
  marketplace_id: string;
  marketing_scope: boolean | null;
}

export type EbayPolicyType = "FULFILLMENT" | "PAYMENT" | "RETURN";

export interface EbayPolicy {
  id: number;
  policy_type: EbayPolicyType;
  ebay_policy_id: string;
  marketplace_id: string;
  name: string | null;
  description: string | null;
  is_default: boolean;
  fetched_at: string;
}

export interface EbayPolicyListResponse {
  items: EbayPolicy[];
  defaults: Record<string, string>;
}

export interface EbayCategory {
  category_id: string;
  name: string;
  full_path: string | null;
  parent_category_id: string | null;
  is_leaf: boolean;
  category_tree_id: string;
}

export interface EbayCategorySearchResponse {
  items: EbayCategory[];
  total: number;
  query: string | null;
  tree_id: string | null;
  cached: number;
}

export type AspectMode = "FREE_TEXT" | "SELECTION_ONLY";
export type AspectCardinality = "SINGLE" | "MULTI";

export interface EbayAspect {
  aspect_name: string;
  is_required: boolean;
  aspect_mode: AspectMode | null;
  cardinality: AspectCardinality | null;
  data_type: string | null;
  allowed_values: string[] | null;
  fetched_at: string;
}

export interface EbayAspectListResponse {
  category_id: string;
  items: EbayAspect[];
  cached: boolean;
}

/**
 * One condition grade a leaf category accepts (`GET /ebay/categories/{id}/conditions`).
 *
 * `condition_id` is eBay's `conditionId` (3000 = "Used"), `condition_code` the Inventory API
 * `ConditionEnum` the publisher sends, and `label` eBay's own wording for it.
 */
export interface EbayCondition {
  condition_id: number;
  condition_code: string;
  label: string;
}

export interface EbayConditionListResponse {
  category_id: string;
  marketplace_id: string;
  items: EbayCondition[];
  /** `false` when eBay published nothing (or has no credentials): the UI keeps its presets. */
  cached: boolean;
}

/**
 * One parcel class from `ebay.postage_presets` (`GET /ebay/postage-presets`, 0 eBay calls).
 *
 * `name` is the stored key the product/offer payloads carry (`small_parcel`), `label` the
 * wording the dropdowns show, and a blank `fulfillment_policy_id` means the item ships under
 * the account's default postage rather than under a policy of its own.
 */
export interface EbayPostagePreset {
  name: string;
  label: string;
  fulfillment_policy_id: string;
  inherits_default: boolean;
}

export interface EbayPostagePresetListResponse {
  /** The preset a draft with no choice of its own pre-selects. */
  default: string;
  items: EbayPostagePreset[];
}

/* ------------------------------------------------------------------------- *
 * Pricing & margin (P5) — `GET/PUT /pricing/defaults`, `POST /pricing/quote`
 *
 * Every amount is **pence**, like `price_cents`. `null` profit means "unknown" (no COGS yet),
 * never £0.00: the calculator refuses to guess, and so does every panel that renders it.
 * ------------------------------------------------------------------------- */

/** One parcel class's cost and buyer-paid postage, as the Settings card edits them. */
export interface MarginPostageAssumption {
  preset: string;
  label: string;
  cost_cents: number;
  charged_cents: number;
  /** The class an item that names none ships under (exactly one row). */
  is_default: boolean;
}

/** `GET /pricing/defaults` — the UK fee assumptions the calculator uses. */
export interface MarginDefaults {
  currency: string;
  final_value_fee_percent: number;
  fixed_fee_cents: number;
  ad_rate_percent: number;
  default_preset: string;
  postage: MarginPostageAssumption[];
  description: string;
}

/** `PUT /pricing/defaults` — omitting `postage` keeps the stored per-class amounts. */
export interface MarginDefaultsUpdate {
  currency?: string;
  final_value_fee_percent: number;
  fixed_fee_cents: number;
  ad_rate_percent: number;
  postage?: { preset: string; cost_cents: number; charged_cents: number }[];
}

/** `POST /pricing/quote` — the live preview beside a price field (0 eBay calls). */
export interface MarginQuoteRequest {
  price_cents?: number | null;
  cost_cents?: number | null;
  postage_cost_cents?: number | null;
  postage_preset?: string | null;
  /** The item's Promoted Listings override; omit for the account default, `0` for no ad fee. */
  ad_rate_pct?: number | null;
}

/** One item's margin, line by line (mirrors `app/services/pricing.py`). */
export interface MarginBreakdown {
  currency: string;
  price_cents: number | null;
  buyer_postage_cents: number;
  gross_cents: number | null;
  final_value_fee_percent: number;
  final_value_fee_cents: number | null;
  fixed_fee_cents: number;
  ad_rate_percent: number;
  /** `product` when the item's own override applied, else the account default. */
  ad_rate_source: "product" | "default";
  ad_fee_cents: number | null;
  total_fees_cents: number | null;
  cost_cents: number | null;
  cost_known: boolean;
  postage_cost_cents: number;
  /** `product` when the owner typed a postage cost, `preset` when the class supplied it. */
  postage_cost_source: "product" | "preset";
  postage_preset: string;
  net_profit_cents: number | null;
  margin_percent: number | null;
  roi_percent: number | null;
  break_even_price_cents: number | null;
}

/** Catalogue totals — they cover only the items that have both a price and a cost. */
export interface MarginSummary {
  /** The currency every total is in (the assumptions' currency). */
  currency: string;
  items: number;
  cost_known: number;
  cost_missing: number;
  net_profit_items: number;
  gross_cents: number;
  fees_cents: number;
  postage_cents: number;
  cogs_cents: number;
  net_profit_cents: number | null;
  margin_percent: number | null;
}

/* ------------------------------------------------------------------------- *
 * eBay UK comps (P5) — a free sold-search link, plus opt-in asking prices
 * ------------------------------------------------------------------------- */

/** `GET /ebay/comps/link` — eBay UK's sold/completed search for one product (0 calls). */
export interface EbayCompsLink {
  product_id: number;
  /** The phrase actually searched: the owner's override when given, else the generated one. */
  query: string;
  /** The generated phrase (brand + opening title words, no product code) — what Reset restores. */
  default_query: string;
  /** `null` when there is nothing to search for yet (no title, no override). */
  url: string | null;
  category_id: string | null;
  note: string;
}

/** One active listing from a Browse snapshot — an *asking* price, never a sale. */
export interface EbayComp {
  title: string;
  price_cents: number | null;
  currency: string;
  condition: string | null;
  url: string | null;
  image_url: string | null;
  location: string | null;
}

/** `POST /ebay/comps` — one Browse call, or `available: false` with eBay's reason. */
export interface EbayCompsSnapshot {
  product_id: number;
  query: string;
  marketplace_id: string;
  kind: "active";
  /** Always says these are asking prices, not sold prices. */
  notice: string;
  items: EbayComp[];
  total: number;
  median_price_cents: number | null;
  low_price_cents: number | null;
  high_price_cents: number | null;
  ebay_calls: number;
  available: boolean;
  error: string | null;
  link: EbayCompsLink;
}

export interface PolicySyncResponse {
  marketplace_id: string;
  counts: Record<string, number>;
  total: number;
  defaults_applied: Record<string, string>;
  fetched_at: string;
}

/** Result of `POST /ebay/sync/location`: the offer's `merchantLocationKey`, created if needed. */
export interface LocationSyncResponse {
  marketplace_id: string;
  key: string;
  created: boolean;
  existing: string[];
  address: Record<string, string>;
  stored: boolean;
}

export interface CategorySyncResponse {
  tree_id: string;
  marketplace_id: string;
  categories: number;
  tree_version: string | null;
  fetched_at: string;
}

export interface AspectSyncResponse {
  tree_id: string;
  categories: string[];
  aspects: number;
  per_category: Record<string, number>;
  fetched_at: string;
}

/* --- Settings ------------------------------------------------------------- */

export interface SettingEntry {
  key: string;
  value: unknown;
  description: string | null;
  updated_at: string | null;
}

export interface SettingsListResponse {
  items: SettingEntry[];
}

export interface StorageTestResponse {
  ok: boolean;
  backend: string;
  key: string;
  url: string | null;
  error: string | null;
  error_code: string | null;
  latency_ms: number;
}

/* --- Database backups (roadmap P2-11) ------------------------------------- */

export type BackupTrigger = "SCHEDULED" | "MANUAL";
export type BackupRunStatus = "RUNNING" | "SUCCEEDED" | "FAILED";

export interface BackupRun {
  id: number;
  trigger: BackupTrigger;
  status: BackupRunStatus;
  bucket: string;
  object_key: string | null;
  size_bytes: number | null;
  compressed_bytes: number | null;
  sha256: string | null;
  table_count: number | null;
  duration_ms: number | null;
  error: string | null;
  started_at: string;
  finished_at: string | null;
}

export interface BackupStatusResponse {
  configured: boolean;
  enabled: boolean;
  bucket: string;
  prefix: string;
  interval_hours: number;
  retention_days: number;
  running: boolean;
  due_now: boolean;
  next_due_at: string | null;
  latest: BackupRun | null;
  last_success: BackupRun | null;
  recent: BackupRun[];
}

export interface BackupRunResponse {
  run: BackupRun;
  pruned: string[];
}



/** `GET/PUT /ai/rules` — the effective SEO rules plus the built-in defaults. */
export interface SeoRulesResponse {
  rules: Record<string, unknown>;
  defaults: Record<string, unknown>;
}

export interface SeoRulesUpdate {
  rules: Record<string, unknown>;
}

/* ------------------------------------------------------------------------- *
 * Inventory — live listing management (mirrors app/schemas/inventory.py)
 * ------------------------------------------------------------------------- */

/** Listing state, **derived** from the offer: `PUBLISHED` + 0 units is `OUT_OF_STOCK`. */
export const INVENTORY_STATES = [
  "LIVE",
  "OUT_OF_STOCK",
  "ENDED",
  "SOLD",
  "NOT_LISTED",
] as const;

export type InventoryState = (typeof INVENTORY_STATES)[number];

/** eBay offer lifecycle (mirrors `app.db.enums.OfferStatus`). */
export const OFFER_STATUSES = [
  "CREATED",
  "PUBLISHED",
  "ENDED",
  "SOLD",
  "SUSPENDED",
  "ERROR",
] as const;

export type OfferStatus = (typeof OFFER_STATUSES)[number];

/** eBay Promoted Listings ad lifecycle (mirrors `app.db.enums.AdStatus`). */
export const AD_STATUSES = ["ACTIVE", "PAUSED", "ENDED", "REMOVED", "UNKNOWN"] as const;

export type AdStatus = (typeof AD_STATUSES)[number];

/** Promoted Listings state of one inventory row: assumption vs what eBay confirmed. */
export interface InventoryAd {
  /** The item's own override (percent); `null` = account default, `0` = explicitly not promoted. */
  ad_rate_pct: number | null;
  /** The rate an Apply would send right now; `null` when the item must not be promoted. */
  effective_ad_rate_pct: number | null;
  ad_id: string | null;
  ad_status: AdStatus | null;
  /** The bid percentage eBay last confirmed (`null` when no ad is on record). */
  live_ad_rate_pct: number | null;
}

/** The `sort` values `GET /inventory` accepts (mirrors `inventory_service.SORT_KEYS`). */
export type InventorySort =
  | "updated"
  | "newest"
  | "oldest"
  | "title"
  | "price"
  | "quantity"
  | "sku"
  | "bin"
  | "stale";


/** KPI bar numbers: the whole catalogue, not the current page or filter. */
export interface InventoryCounts {
  total: number;
  live: number;
  out_of_stock: number;
  ended: number;
  sold: number;
  not_listed: number;
  /** Rows whose Seller Hub copy drifted from the local listing. */
  with_drift: number;
  /** Rows flagged missing on eBay (still published locally, inside the grace window). */
  missing_on_ebay: number;
  /**
   * Profit totals. They sum only items with both a price and a COGS and say how many that was
   * (`net_profit_items`) and how many still need one (`cost_missing`) — never a fake £0.00.
   */
  margin: MarginSummary;
}

/** One row of `GET /api/v1/inventory`. */
export interface InventoryItem {
  product_id: number;
  sku_code: string;
  status: ProductStatus;
  state: InventoryState;

  title: string | null;
  description: string | null;
  brand: string | null;
  product_code: string | null;
  category_id: string | null;
  category_name: string | null;
  category_path: string | null;
  /** Who picked the category: `"manual"` (the owner — AI never overwrites it) or `"ai"`. */
  category_source: "manual" | "ai" | null;
  item_specifics: Record<string, unknown>;
  condition_code: string | null;
  condition_description: string | null;

  price_cents: number | null;
  currency: string;
  quantity: number;
  quantity_sold: number;
  /** What the item cost to acquire (local only). `null` means the margin is unknown. */
  cost_cents: number | null;
  /** The owner's outbound postage estimate; `null` uses the parcel class's default. */
  postage_cost_cents: number | null;
  margin: MarginBreakdown;
  /** Promoted Listings state: the item override, effective rate and what eBay confirmed. */
  ad: InventoryAd;

  storage_bin: string | null;
  /** Parcel class from `ebay.postage_presets` (P3); `null` inherits the account default. */
  postage_preset: string | null;
  /** A raw policy id that beats the preset, or `null` when the item uses its preset. */
  fulfillment_policy_id: string | null;
  ebay_offer_id: string | null;
  ebay_listing_id: string | null;
  ebay_marketplace_id: string | null;
  offer_status: OfferStatus | null;

  listed_at: string | null;
  sold_at: string | null;
  ended_at: string | null;
  last_synced_at: string | null;
  last_sync_error: string | null;
  updated_at: string;

  /** Day-0 of the stale clock: `COALESCE(refreshed_at, published_at)` (P7). */
  stale_since: string | null;
  /** Whole days since `stale_since`; `null` when the row was never listed. */
  stale_days: number | null;
  refreshed_at: string | null;
  refresh_count: number;
  /** The listing id the most recent refresh withdrew. */
  previous_listing_id: string | null;
  /** `true` when a refresh withdrew the offer and never republished it — resumable. */
  refresh_pending: boolean;

  /** Seller Hub content fields that differ from eBay (flag-only until resolved). */
  drift_fields: string[];
  drift_detected_at: string | null;
  /** Set while the listing is flagged missing on eBay (inside the grace window). */
  missing_on_ebay_at: string | null;
  has_drift: boolean;
  missing_on_ebay: boolean;

  photo_count: number;
  primary_photo_id: number | null;
  /**
   * Cache key of the primary photo's thumbnail (`{revision}-{sha256[:12]}`). Photo ids are
   * recycled after a draft is deleted, so the id alone cannot key the browser cache.
   */
  primary_photo_version: string | null;
}

/** The drawer's payload: the row plus its listing photos. */
export interface InventoryDetail extends InventoryItem {
  photos: Photo[];
}

export interface InventoryPage extends Paginated<InventoryItem> {
  counts: InventoryCounts;
}

/** The fields `PATCH /inventory/{id}` accepts — price/quantity is 1 eBay call, copy is 2. */
export interface InventoryUpdatePayload {
  title?: string | null;
  description?: string | null;
  brand?: string | null;
  product_code?: string | null;
  category_id?: string | null;
  category_name?: string | null;
  category_path?: string | null;
  item_specifics?: Record<string, string> | null;
  condition_code?: string | null;
  condition_description?: string | null;
  price_cents?: number | null;
  quantity?: number | null;
  storage_bin?: string | null;
  /** Local money (0 eBay calls): COGS and the outbound postage estimate. `null` clears. */
  cost_cents?: number | null;
  postage_cost_cents?: number | null;
  /**
   * Promoted Listings ad rate override (percent). Local only (0 eBay calls): a live ad changes
   * only through the explicit Apply / Remove actions.
   */
  ad_rate_pct?: number | null;
  /** Postage rides on the offer, so changing either of these is the 2-call copy path. */
  postage_preset?: string | null;
  fulfillment_policy_id?: string | null;
}

export interface InventoryEditResponse {
  item: InventoryDetail;
  ebay_calls: number;
  price_quantity_updated: boolean;
  details_updated: boolean;
  offer_id: string | null;
  warnings: string[];
}

export interface InventoryEndResponse {
  item: InventoryDetail;
  ebay_calls: number;
  listing_id: string | null;
}

/** Body of `POST /inventory/{id}/reopen` — every field is optional. */
export interface InventoryReopenRequest {
  /** Audit note recorded on the `ENDED → DRAFT` status row. */
  reason?: string;
  /** Also clear the category pick so the next AI run can re-ground it from the photos. */
  reset_category?: boolean;
}

export interface InventoryReopenResponse {
  item: InventoryDetail;
  /** The dead listing id archived into `previous_listing_id`. */
  previous_listing_id: string | null;
  category_reset: boolean;
}

export type SyncScope = "CATALOGUE" | "SELECTED" | "SINGLE";
export type SyncRunStatus = "RUNNING" | "COMPLETED" | "COMPLETED_WITH_ERRORS" | "FAILED";
export type SyncTrigger = "MANUAL" | "WORKER";
export type SyncChangeKind = "PRICE" | "QUANTITY" | "STATUS" | "CONTENT" | "LISTING_MISSING";
export type SyncChangeResolution =
  | "APPLIED_FROM_EBAY"
  | "CONFLICT"
  | "ACKNOWLEDGED"
  | "PULLED_LOCALLY"
  | "PUSHED_TO_EBAY"
  | "MARKED_ENDED"
  | "AUTO_RESOLVED";

/** One product a sync skipped before spending a call. */
export interface SyncSkip {
  product_id: number;
  sku_code: string;
  code: string;
  message: string;
}

/** Body of `POST /inventory/sync` and `POST /inventory/sync/estimate` (every field optional). */
export interface InventorySyncRequest {
  product_ids?: number[];
  include_untracked?: boolean;
  include_orders?: boolean;
}

export interface InventorySyncEstimateItem {
  product_id: number;
  sku_code: string;
  title: string | null;
  eligible: boolean;
  code: string | null;
  message: string | null;
  calls: number;
}

/** Result of `POST /inventory/sync/estimate` — **0 eBay calls**. */
export interface InventorySyncEstimate {
  marketplace_id: string;
  scope: SyncScope;
  include_untracked: boolean;
  include_orders: boolean;
  items: InventorySyncEstimateItem[];
  eligible: number;
  skipped: number;
  inventory_calls: number;
  offer_lookups: number;
  orders_calls: number;
  /** Upper bound on the per-order label follow-ups (`EBAY_LABEL_DETAIL_MAX_CALLS`). */
  label_calls: number;
  ebay_calls: number;
}

/** Result of either sync route: what was read, what changed and what it cost. */
export interface InventorySyncResponse {
  marketplace_id: string;
  run_id: number | null;
  scope: SyncScope;
  inventory_items: number;
  offers_seen: number;
  orders_seen: number;
  products_scanned: number;
  products_updated: number;
  listings_updated: number;
  sold_skus: number;
  /** Pick-list rows written from the same order feed (0 when it was refused). */
  dispatch_units: number;
  /** Per-order label follow-ups spent (capped by `EBAY_LABEL_DETAIL_MAX_CALLS`). */
  label_calls: number;
  ebay_calls: number;
  skipped: SyncSkip[];
  conflicts: number;
  drift_detected: number;
  missing_listings: number;
  changes_recorded: number;
  started_at: string;
  finished_at: string;
  orders_error: string | null;
  errors: string[];
}

/** One `inventory_sync_runs` audit row. */
export interface SyncRun {
  id: number;
  scope: SyncScope;
  triggered_by: SyncTrigger;
  status: SyncRunStatus;
  marketplace_id: string;
  product_id: number | null;
  requested_ids: number[] | null;
  products_scanned: number;
  products_updated: number;
  listings_updated: number;
  skipped: number;
  conflicts: number;
  drift_detected: number;
  missing_listings: number;
  changes_recorded: number;
  ebay_calls: number;
  orders_error: string | null;
  errors: string[];
  started_at: string;
  finished_at: string | null;
}

export interface SyncRunPage {
  items: SyncRun[];
  total: number;
  page: number;
  page_size: number;
}

/** One `listing_sync_changes` row (open when `resolution === "CONFLICT"`). */
export interface SyncChange {
  id: number;
  sync_run_id: number | null;
  product_id: number;
  listing_id: number | null;
  kind: SyncChangeKind;
  field: string | null;
  ebay_value: unknown;
  local_value: unknown;
  resolution: SyncChangeResolution;
  message: string | null;
  resolved_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface SyncRunDetail extends SyncRun {
  changes: SyncChange[];
}

export interface SyncChangeList {
  items: SyncChange[];
  total: number;
  open_count: number;
}

export type SyncChangeResolveAction =
  | "ACKNOWLEDGE"
  | "PULL_LOCALLY"
  | "PUSH_LOCAL"
  | "MARK_ENDED";

export interface SyncChangeResolveResponse {
  change: SyncChange;
  item: InventoryDetail | null;
  ebay_calls: number;
  message: string | null;
}

/** `app_settings['ebay.sync_policy']` — the two-way Seller Hub sync policy. */
export interface SyncPolicy {
  auto_pull_content: boolean;
  auto_end_missing: boolean;
  missing_grace_minutes: number;
}

/* ------------------------------------------------------------------------- *
 * Stale stock end & recreate — `POST /inventory/refresh[/estimate]` (P7)
 *
 * `estimate` is pure arithmetic (**0 eBay calls**): withdraw 1 + reprice 0|1 + publish ⌈N/25⌉
 * (+ ad ⌈promoted/25⌉). `refresh` executes exactly that plan, committing after every stage.
 * ------------------------------------------------------------------------- */

/** Body of both refresh routes: explicit ids (≤ 25) or `stale_days` auto-targeting. */
export interface InventoryRefreshRequest {
  product_ids?: number[];
  /** Auto-target LIVE listings at least this many days stale (server-side selection). */
  stale_days?: number;
  /** Price cut applied on relist, 0–90% (0 keeps the current price). */
  markdown_pct?: number;
  /**
   * Optional minimum margin % the markdown may not cross; `null` = no floor and `0` = "not
   * below break-even". Only read when `markdown_pct > 0`, so a plain recreate never needs a COGS.
   */
  min_margin_pct?: number | null;
}

/** One product in the 0-call estimate. */
export interface InventoryRefreshEstimateItem {
  product_id: number;
  sku_code: string;
  title: string | null;
  eligible: boolean;
  /** Why the row would be skipped (`NO_COST`, `OPEN_ORDER`, `STATUS_LOCKED`, …). */
  code: string | null;
  message: string | null;
  stale_days: number | null;
  current_price_cents: number | null;
  /** The price that would be sent (markdown applied, margin floor respected). */
  price_cents: number | null;
  floor_price_cents: number | null;
  below_floor: boolean;
  needs_withdraw: boolean;
  needs_update: boolean;
  /** Withdraw + update calls attributable to this item (the publish chunk is pooled). */
  calls: number;
  warnings: string[];
}

export interface InventoryRefreshEstimate {
  marketplace_id: string;
  stale_days: number | null;
  markdown_pct: number;
  min_margin_pct: number | null;
  items: InventoryRefreshEstimateItem[];
  eligible: number;
  skipped: number;
  /** Stale rows beyond the 25-item batch cap that this run would not touch. */
  overflow: number;
  withdraw_calls: number;
  update_calls: number;
  publish_calls: number;
  ad_calls: number;
  ebay_calls: number;
  chunk_size: number;
  /** Why the ad stage would do nothing (`DISABLED` / `NOT_LINKED` / `SCOPE_MISSING`). */
  ad_reason: string | null;
}

export type InventoryRefreshOutcome = "REFRESHED" | "SKIPPED" | "FAILED";

/** What happened to one product in an executed refresh. */
export interface InventoryRefreshRow {
  product_id: number;
  sku_code: string;
  title: string | null;
  outcome: InventoryRefreshOutcome;
  code: string | null;
  message: string | null;
  stale_days: number | null;
  current_price_cents: number | null;
  price_cents: number | null;
  floor_price_cents: number | null;
  below_floor: boolean;
  previous_listing_id: string | null;
  listing_id: string | null;
  refreshed_at: string | null;
  refresh_count: number | null;
  warnings: string[];
}

/** Result of `POST /inventory/refresh`: one row per requested product plus the calls spent. */
export interface InventoryRefreshResponse {
  marketplace_id: string;
  markdown_pct: number;
  min_margin_pct: number | null;
  stale_days: number | null;
  rows: InventoryRefreshRow[];
  refreshed: number;
  skipped: number;
  failed: number;
  ebay_calls: number;
  started_at: string;
  finished_at: string;
  ad_summary: Record<string, unknown> | null;
}

/* ------------------------------------------------------------------------- *
 * Unified dispatch queue (Phase 2B) — `GET /dispatch`, `/dispatch/vinted/refresh`
 *
 * One pick list across eBay and Vinted. Every route is a local read or a local write (0
 * network calls) and **no field here is money**: identity, quantity, timestamps, fulfillment.
 *
 * The legacy `/inventory/dispatch` list was retired in the dispatch overhaul (Phase 1): this
 * queue is the only pick list, and a bought label (`label_ready`) is not a dispatch.
 * ------------------------------------------------------------------------- */

/** Which marketplace the parcel was sold on. */
export type DispatchChannel = "EBAY" | "VINTED";

/**
 * The four stages a parcel moves through, derived from its stamps (never a stored column).
 *
 * `OPEN` → `PICKED` → `PACKED` → `DISPATCHED`; every stage is a timestamp, so the row stays on
 * screen from one stage to the next and can always be walked back.
 */
export type DispatchStage = "OPEN" | "PICKED" | "PACKED" | "DISPATCHED";

/** The stage tabs: one stage, `ALL` (the whole history) or `ACTIVE` (nothing dispatched yet). */
export type DispatchStageFilter = DispatchStage | "ALL" | "ACTIVE";

/** One pick row: what to pull, where the shelf is, and the parcel's fulfillment basics. */
export interface DispatchItem {
  unit_id: number;
  channel: DispatchChannel;
  product_id: number;
  sku_code: string;
  title: string | null;
  storage_bin: string | null;
  /** The channel's own order id (eBay order id, Dotb order uuid). */
  order_ref: string;
  marketplace_id: string;
  to_pick: number;
  /** Units still on the shelf — `available < to_pick` is a short pick. */
  available: number;
  ordered_at: string | null;
  picked_at: string | null;
  /** Stamped when the parcel is boxed. */
  packed_at: string | null;
  /** Stamped when the parcel left — only ever by the operator. */
  dispatched_at: string | null;
  /** Set when eBay reported the order `FULFILLED`: a label exists (orthogonal to `stage`). */
  label_purchased_at: string | null;
  /** Where the row is right now, derived from the three stamps. */
  stage: DispatchStage;
  /** The product's primary photo, else the Vinted item's own thumbnail. */
  thumbnail_url: string | null;
  buyer_name: string | null;
  /** The buyer's postcode from the feed's `shipTo` — what the printed sheet matches on. */
  buyer_postcode: string | null;
  account_login: string | null;
  shipping_deadline_date: string | null;
  carrier_name: string | null;
  tracking_code: string | null;
  /** A label that already exists on the mirror; linking to it never orders one. */
  shipping_label_url: string | null;
  /** `true` when a label is on record: an eBay `FULFILLED` stamp or a Vinted mirror label. */
  label_ready: boolean;
}

/** A pickable Vinted item with no catalogue link: a warning line, not a pick row. */
export interface DispatchUnlinkedItem {
  order_ref: string;
  title: string | null;
  sku_code: string | null;
  buyer_name: string | null;
  shipping_deadline_date: string | null;
  carrier_name: string | null;
  shipping_label_url: string | null;
  thumbnail_url: string | null;
}

/** `GET /dispatch` — the queue, its header numbers and the unlinked Vinted warning lines. */
export interface DispatchQueue {
  items: DispatchItem[];
  /** Rows returned (one per order and SKU). */
  total: number;
  /** Every open row on the requested channels, capped by nothing. */
  open_total: number;
  /** Physical units to pull across the open rows returned. */
  units: number;
  /** Distinct parcels across the open rows returned. */
  orders: number;
  /** Open rows the shelf cannot cover (`available < to_pick`). */
  short: number;
  /** Returned rows already picked (the PICKED / PACKED / DISPATCHED stages). */
  picked: number;
  /** Boxed parcels waiting to leave on the requested channels (uncapped, every channel read). */
  packed: number;
  /** Rows returned with no label on record (`label_ready` false). */
  labels_pending: number;
  /** Returned rows per channel. */
  by_channel: Partial<Record<DispatchChannel, number>>;
  /** `true` when `limit` dropped rows from this response. */
  truncated: boolean;
  /** Pickable Vinted items with no catalogue link (always the exact count). */
  unlinked_vinted_count: number;
  unlinked_vinted_items: DispatchUnlinkedItem[];
}

/** `POST /dispatch/{unit_id}/pick` — idempotent; `remaining` counts every channel. */
export interface DispatchPickResult {
  item: DispatchItem;
  already_picked: boolean;
  remaining: number;
}

/** `POST /dispatch/{unit_id}/unpick` — the deliberate undo of a mis-tap. */
export interface DispatchUnpickResult {
  item: DispatchItem;
  already_open: boolean;
  remaining: number;
}

/**
 * `POST /dispatch/{unit_id}/{pack,unpack,dispatch,undispatch}` — one shape for all four.
 *
 * `already` is the idempotence flag (a double tap, or an undo of something never done);
 * `stage` is the row's stage after the call and `remaining` counts unpicked rows on both
 * channels. Every one of these routes is a local write: 0 network calls, stock never moves.
 */
export interface DispatchStageResult {
  item: DispatchItem;
  already: boolean;
  stage: DispatchStage;
  remaining: number;
}

/**
 * `POST /dispatch/packed/dispatch` — "Dispatch all packed" in one tap (0 network calls).
 *
 * Only rows whose stage was `PACKED` move: `already` counts the rows that had left before this
 * call, `skipped` the rows that were not packed and were left alone, and `without_label` the
 * parcels that went out with no label on record (a warning, never a block).
 */
export interface DispatchBulkResult {
  dispatched: number;
  already: number;
  skipped: number;
  without_label: number;
  /** Unpicked (OPEN) rows left on the requested channels after the call. */
  remaining: number;
}

/** `POST /dispatch/vinted/refresh` — a local re-derive of the Vinted rows, 0 Dotb calls. */
export interface DispatchVintedRefreshResult {
  written: number;
  open_total: number;
  unlinked_vinted_count: number;
  unlinked_vinted_items: DispatchUnlinkedItem[];
}

/* ------------------------------------------------------------------------- *
 * Promoted Listings Standard (P6) — `/marketing/*` and the inventory ad actions
 *
 * Reads of the campaign link are 0 eBay calls; verify is 1, ensure 1–3, and every ad action
 * is ⌈N/25⌉ and reports its `ebay_calls` in the response.
 * ------------------------------------------------------------------------- */

/** `GET /marketing/campaign` — the stored campaign link and auto-advertise switch (0 calls). */
export interface PromotedListings {
  marketplace_id: string;
  campaign_id: string;
  campaign_name: string;
  auto_advertise: boolean;
  campaign_status: string | null;
  verified_at: string | null;
}

/** `PUT /marketing/campaign` — local settings only (0 calls). */
export interface PromotedListingsUpdate {
  campaign_id?: string | null;
  campaign_name?: string | null;
  auto_advertise?: boolean | null;
}

/** `POST /marketing/campaign/ensure` — verify/find/create (1–3 calls). */
export interface CampaignEnsureRequest {
  create?: boolean;
  campaign_name?: string | null;
}

/** Result of ensure/verify: the stored document plus what the call did and cost. */
export interface CampaignMutationResponse {
  campaign: PromotedListings;
  created: boolean;
  verified: boolean;
  ebay_calls: number;
  warnings: string[];
}

export type AdBatchAction = "APPLY" | "REMOVE";

/** What one ad action did to one product. */
export interface AdBatchRow {
  product_id: number;
  sku_code: string | null;
  outcome: BatchOutcomeStatus;
  code: string | null;
  message: string | null;
  ad_id: string | null;
  ad_rate_pct: number | null;
  ad_status: AdStatus | null;
}

/** The per-SKU ledger of one ad action plus the calls it spent. */
export interface AdBatchResponse {
  action: AdBatchAction | "SYNC";
  campaign_id: string | null;
  total: number;
  succeeded: number;
  skipped: number;
  failed: number;
  ebay_calls: number;
  results: AdBatchRow[];
}

/** `POST/DELETE /inventory/{id}/ad` and `POST /inventory/{id}/ads/sync` — one listing. */
export interface InventoryAdResponse {
  item: InventoryDetail;
  ad: InventoryAd;
  outcome: BatchOutcomeStatus;
  code: string | null;
  message: string | null;
  ebay_calls: number;
}


/* ------------------------------------------------------------------------- *
 * eBay Finances — `/finances/*` (P9)
 *
 * Reads are 0-call local reads from the synced mirror; `POST /finances/sync` costs 3+
 * calls and reports `ebay_calls`. Money is integer pence and `amount_cents` is signed
 * (eBay reports a positive magnitude plus `bookingEntry: CREDIT | DEBIT`).
 * ------------------------------------------------------------------------- */

export type FinancesSyncStatus = "RUNNING" | "COMPLETED" | "COMPLETED_WITH_ERRORS" | "FAILED";

export type VatScheme = "NONE" | "STANDARD" | "FLAT_RATE" | "MARGIN";

/** `accounting.uk_vat` — the UK VAT assumptions the breakdown uses (0 eBay calls). */
export interface VatSettings {
  vat_scheme: VatScheme;
  vat_rate_pct: number;
  flat_rate_pct: number;
  ebay_fees_include_vat: boolean;
}

/**
 * The `accounting.vinted_invoicing` document (migration 0018, backfilled by 0019).
 * The two counters are owned by the issuer — the Settings card preserves them verbatim.
 */
export interface VintedInvoicingSettings {
  enabled: boolean;
  invoice_prefix: string;
  next_invoice_number: number;
  credit_note_prefix: string;
  next_credit_note_number: number;
  /** 0 means "not configured": a VAT-registered seller falls back to the UK 20% standard. */
  vat_rate_pct: number;
  issue_on: "DELIVERED_HOLD" | "CLEARED_AVAILABLE";
  notes: string;
  /** Vinted catalog ids zero-rated when neither the product nor an override decides. */
  zero_rated_catalog_ids: number[];
  auto_issue_on_sync: boolean;
  hold_unlinked_for_vat_review: boolean;
}

/** The `accounting.seller_identity` document printed on every Vinted invoice. */
export interface VintedSellerIdentity {
  legal_name: string;
  trading_name: string;
  address_line1: string;
  address_line2: string;
  city: string;
  postal_code: string;
  country_code: string;
  email: string;
  phone: string;
  vat_registered: boolean;
  vat_number: string;
  company_number: string;
  place_of_registration: string;
}

/** `POST /finances/sync` and `/sync/estimate` body. */
export interface FinancesSyncRequest {
  days?: number | null;
  force?: boolean;
}

/** What a sync will cost (3 calls minimum) and what is already cached. */
export interface FinancesSyncEstimate {
  marketplace_id: string;
  window_start: string;
  window_end: string;
  window_days: number;
  estimated_calls: number;
  local_payouts: number;
  local_transactions: number;
  last_synced_at: string | null;
  status: FinancesSyncStatus | null;
  funds_summary_fetched_at: string | null;
  finances_scope: boolean | null;
}

/** What the sync did and how many eBay calls it spent. */
export interface FinancesSyncResult {
  marketplace_id: string;
  window_start: string;
  window_end: string;
  status: FinancesSyncStatus;
  skipped: boolean;
  run_id: number | null;
  payouts_fetched: number;
  payouts_upserted: number;
  transactions_fetched: number;
  transactions_upserted: number;
  fees_recorded: number;
  reconciled_payouts: number;
  unreconciled_payouts: number;
  unmatched_transactions: number;
  ebay_calls: number;
  funds_summary_fetched: boolean;
  errors: string[];
  started_at: string | null;
  finished_at: string | null;
}

/** Available / Processing / On Hold from the cached `sellerFundsSummary` (0 calls). */
export interface FinancesFundsSummary {
  available_cents: number | null;
  processing_cents: number | null;
  on_hold_cents: number | null;
  currency: string | null;
  fetched_at: string | null;
  raw_present: boolean;
}

/** One payout's full breakdown — mirrors `PayoutBreakdown` field for field. */
export interface FinancesBreakdown {
  payout_id: string;
  payout_status: string;
  payout_date: string | null;
  currency: string;
  payout_amount_cents: number;
  transaction_count: number;
  gross_sales_cents: number;
  refunds_cents: number;
  shipping_labels_cents: number;
  other_charges_cents: number;
  transaction_total_cents: number;
  selling_fees_cents: number;
  ad_fees_cents: number;
  other_fees_cents: number;
  total_fees_cents: number;
  ebay_collected_tax_cents: number;
  reconciled: boolean;
  difference_cents: number;
  foreign_currency_transactions: number;
  net_payout_after_shipping_cents: number;
  matched_cogs_cents: number;
  cogs_matched_orders: number;
  missing_cogs_orders: string[];
  profit_cogs_complete: boolean;
  realized_net_profit_cents: number | null;
  vat_scheme: VatScheme;
  seller_output_vat_cents: number;
  fee_input_vat_cents: number;
  currencies: string[];
  currency_mismatch: boolean;
  warnings: string[];
}

export interface FinancesPayout {
  payout_id: string;
  marketplace_id: string;
  payout_status: string;
  payout_date: string | null;
  amount_cents: number;
  currency: string;
  bank_reference: string | null;
  instrument_type: string | null;
  instrument_last4: string | null;
  transaction_count: number | null;
  synced_at: string;
}

export interface FinancesPayoutRow {
  payout: FinancesPayout;
  breakdown: FinancesBreakdown;
}

export interface FinancesPayoutPage {
  items: FinancesPayoutRow[];
  total: number;
  limit: number;
  offset: number;
}

export interface FinancesFee {
  fee_type: string;
  amount_cents: number;
  currency: string;
  booking_entry: string | null;
  line_item_id: string | null;
  fee_memo: string | null;
}

export interface FinancesTransaction {
  transaction_id: string;
  payout_id: string | null;
  transaction_type: string;
  transaction_status: string | null;
  booking_entry: string | null;
  transaction_date: string | null;
  amount_cents: number;
  currency: string;
  total_fee_amount_cents: number | null;
  ebay_collected_tax_cents: number | null;
  order_id: string | null;
  order_line_item_id: string | null;
  sales_record_reference: string | null;
  fees: FinancesFee[];
}

export interface FinancesPayoutDetail {
  payout: FinancesPayout;
  breakdown: FinancesBreakdown;
  transactions: FinancesTransaction[];
  ebay_calls: number;
  refreshed: boolean;
  /** The Xero state for this payout: flags + staged/pushed documents (0 Xero calls). */
  xero: XeroPayoutState | null;
}

export interface FinancesSummary {
  marketplace_id: string;
  window_start: string;
  window_end: string;
  window_days: number;
  currency: string;
  payouts_count: number;
  payout_total_cents: number;
  gross_sales_cents: number;
  refunds_cents: number;
  shipping_labels_cents: number;
  other_charges_cents: number;
  selling_fees_cents: number;
  ad_fees_cents: number;
  other_fees_cents: number;
  total_fees_cents: number;
  ebay_collected_tax_cents: number;
  reconciled_payouts: number;
  unreconciled_payouts: number;
  matched_cogs_cents: number;
  missing_cogs_orders: number;
  profit_cogs_complete: boolean;
  vat_scheme: VatScheme;
  seller_output_vat_cents: number;
  fee_input_vat_cents: number;
  net_payout_after_shipping_cents: number;
  realized_net_profit_cents: number | null;
  mixed_currencies: string[];
  funds: FinancesFundsSummary;
  last_synced_at: string | null;
  warnings: string[];
}


/* ------------------------------------------------------------------------- *
 * Xero (P2-9) — direct, manual-only, dormant by default
 *
 * `GET /xero/status`, `authorize`, `DELETE /xero/connection` and the payout
 * `preview`/`stage` routes cost **0 Xero calls**. `GET /xero/accounts` costs 2 (the manual
 * verify/load button) and `push` spends what it needs and reports `xero_calls`. Documents
 * are `ACCREC` invoices (positive payouts), `ACCPAY` bills (negative) or `MANUAL_JOURNAL`
 * (the opt-in COGS journal); the split-month pair uses `rollover_prev` + `payout`.
 * ------------------------------------------------------------------------- */

export type XeroKind = "payout" | "cogs";
export type XeroDocType = "ACCREC" | "ACCPAY" | "MANUAL_JOURNAL";
export type XeroDocStatus = "PLANNED" | "STAGED" | "PUSHED" | "FAILED";

/** One mapped account: the Xero code, its name and the line tax type to send. */
export interface XeroMappingAccount {
  code: string;
  name: string;
  tax_type: string;
}

/** `accounting.xero_mapping` — the seeded LMB40-LMB49 document plus the opt-in fields. */
export interface XeroMapping {
  accounts: Record<string, XeroMappingAccount>;
  export_tax_type: string;
  zero_rated_orders: string[];
  verified: boolean;
  cogs_expense_account: string;
  inventory_asset_account: string;
}

export interface XeroStatusResponse {
  configured: boolean;
  push_enabled: boolean;
  push_ready: boolean;
  push_status: string;
  connected: boolean;
  tenant_id: string | null;
  tenant_name: string | null;
  connected_at: string | null;
  token_expires_at: string | null;
  last_refreshed_at: string | null;
  last_error: string | null;
  scopes: string[];
  mapping_verified: boolean;
  mapping: XeroMapping;
}

export interface XeroAuthorizeResponse {
  authorize_url: string;
  state: string;
}

export interface XeroUnlinkResponse {
  removed: number;
}

export interface XeroLineRead {
  description: string;
  account_code: string;
  tax_type: string;
  amount_cents: number;
}

export interface XeroDocumentRead {
  doc_type: XeroDocType;
  part: string;
  status: XeroDocStatus;
  date: string | null;
  reference: string | null;
  total_cents: number;
  currency: string;
  payload: Record<string, unknown>;
  lines: XeroLineRead[];
  /** What the payload tells Xero: `AUTHORISED` / `DRAFT` (invoices) or `POSTED` (journals). */
  xero_status: string;
  xero_document_id: string | null;
  xero_number: string | null;
  idempotency_key: string | null;
  error: string | null;
  attempt_count: number;
  pushed_at: string | null;
  attachment_name: string | null;
  attachment_uploaded_at: string | null;
  stored: boolean;
}

export interface XeroPreviewResponse {
  payout_id: string;
  kind: XeroKind;
  documents: XeroDocumentRead[];
  warnings: string[];
  blocked: string[];
  payout_amount_cents: number;
  currency: string;
  reconciled: boolean;
}

export interface XeroPushResponse {
  payout_id: string;
  kind: XeroKind;
  documents: XeroDocumentRead[];
  warnings: string[];
  xero_calls: number;
  pushed: number;
}

export interface XeroPayoutState {
  configured: boolean;
  push_enabled: boolean;
  push_ready: boolean;
  push_status: string;
  connected: boolean;
  tenant_name: string | null;
  mapping_verified: boolean;
  cogs_configured: boolean;
  documents: XeroDocumentRead[];
}

export interface XeroSlotCheck {
  slot: string;
  code: string;
  expected_name: string;
  tax_type: string;
  found: boolean;
  account_name: string | null;
  account_type: string | null;
  account_status: string | null;
}

export interface XeroAccount {
  code: string;
  name: string;
  type: string;
  status: string;
  tax_type: string;
}

export interface XeroTaxRate {
  name: string;
  tax_type: string;
  status: string;
  components: { name: string; rate: number | null }[];
}

export interface XeroAccountsResponse {
  accounts: XeroAccount[];
  tax_rates: XeroTaxRate[];
  slots: XeroSlotCheck[];
  missing: string[];
  xero_calls: number;
}


/* ------------------------------------------------------------------------- *
 * Vinted via Dotb (P2-12) — the read-only mirror and the local invoicing ledger
 *
 * Every read below is a **0 Dotb call** local read of the mirror. `POST /vinted/sync`
 * is the only route that talks to Dotb and reports `dotb_calls`. Phase 1B adds the
 * local invoicing ledger (`/vinted/invoices…` and the VAT override PATCH) — those routes
 * also make **0 Dotb calls**. Writes back to Vinted stay disabled:
 * `VINTED_WRITE_ENABLED=false`, `VINTED_DIRECT_PUBLISH_ENABLED=false`.
 * ------------------------------------------------------------------------- */

export type VintedOrderLifecycle =
  | "IN_TRANSIT"
  | "DELIVERED_HOLD"
  | "CLEARED_AVAILABLE"
  | "WITHDRAWN"
  | "RETURNED_REFUNDED"
  | "CANCELLED";

/** How a Vinted invoice line is treated for VAT (Phase 1B, migration 0019). */
export type VintedVatTreatment = "STANDARD" | "ZERO";

export type VintedInvoiceDocType = "INVOICE" | "CREDIT_NOTE";

export type VintedEventStatus = "PENDING" | "PROCESSED" | "IGNORED" | "FAILED";

export type VintedSyncStatus = "RUNNING" | "COMPLETED" | "COMPLETED_WITH_ERRORS" | "FAILED";

export type VintedSyncTrigger = "MANUAL" | "WORKER";

export interface VintedAccount {
  dotb_account_id: string;
  login: string | null;
  vinted_id: number | null;
  country: string | null;
  channel: string | null;
  desktop_connected: boolean | null;
  desktop_last_seen_at: string | null;
  bridge_connected: boolean | null;
  bridge_last_seen_at: string | null;
  token_scopes: string | null;
  first_seen_at: string;
  last_synced_at: string;
}

export interface VintedOrder {
  dotb_order_id: string;
  account_login: string | null;
  buyer_login: string | null;
  buyer_name: string | null;
  buyer_country_code: string | null;
  customer_id: string | null;
  title: string | null;
  status: string | null;
  normalized_status: string | null;
  transaction_user_status: string | null;
  lifecycle_state: VintedOrderLifecycle;
  order_date: string | null;
  status_updated_at: string | null;
  shipping_deadline_date: string | null;
  ready_for_pickup_at: string | null;
  delivered_at: string | null;
  estimated_clear_at: string | null;
  cleared_at: string | null;
  refunded_at: string | null;
  cancelled_at: string | null;
  withdrawn_at: string | null;
  currency: string | null;
  original_price_cents: number | null;
  subtotal_cents: number | null;
  subtotal_vat_cents: number | null;
  shipping_cents: number | null;
  shipping_vat_cents: number | null;
  service_fee_cents: number | null;
  vat_rate: string | null;
  payout_cents: number | null;
  gross_profit_cents: number | null;
  total_cost_cents: number | null;
  item_count: number;
  dotb_invoice_id: string | null;
  vinted_order_uuid: string | null;
  vinted_transaction_id: number | null;
  vinted_conversation_uuid: string | null;
  vinted_conversation_id: number | null;
  carrier_name: string | null;
  tracking_code: string | null;
  tracking_url: string | null;
  shipping_label_url: string | null;
  note: string | null;
  ship_name: string | null;
  ship_line1: string | null;
  ship_line2: string | null;
  ship_city: string | null;
  ship_postal_code: string | null;
  ship_country_code: string | null;
  first_seen_at: string;
  last_synced_at: string;
}

export interface VintedOrderItem {
  dotb_order_item_id: string;
  vinted_item_id: string | null;
  vinted_id: number | null;
  title: string | null;
  catalog_id: number | null;
  sku: string | null;
  product_id: number | null;
  location: string | null;
  thumbnail_url: string | null;
  supplier_link: string | null;
  original_price_cents: number | null;
  selling_price_cents: number | null;
  purchase_price_cents: number | null;
  currency: string | null;
  /** Per-order VAT override (`null` = inherit the product / catalog rule / standard). */
  vat_treatment_override: VintedVatTreatment | null;
  /** What an invoice would print right now (override → product → catalog → standard). */
  resolved_vat_treatment: VintedVatTreatment | null;
  first_seen_at: string;
  last_synced_at: string;
}

export interface VintedInvoiceLine {
  dotb_order_item_id: string | null;
  sku: string | null;
  title: string;
  catalog_id: number | null;
  product_id: number | null;
  quantity: number;
  vat_treatment: VintedVatTreatment;
  /** Printed rate label: `"20"`, `"0"`, … */
  vat_rate: string;
  vat_rate_pct: number;
  item_price_cents: number;
  /** `gross_cents - item_price_cents`: the apportioned share of payout minus price. */
  apportioned_delta_cents: number;
  net_cents: number;
  vat_cents: number;
  gross_cents: number;
}

export interface VintedVatBreakdownRow {
  vat_rate: string;
  vat_rate_pct: number;
  vat_treatment: VintedVatTreatment;
  net_cents: number;
  vat_cents: number;
  gross_cents: number;
}

/** One issued document (invoice or credit note) with its frozen line snapshot. */
export interface VintedInvoice {
  id: number;
  order_id: number | null;
  invoice_number: string;
  doc_type: VintedInvoiceDocType;
  sequence_number: number | null;
  issued_at: string | null;
  tax_point_date: string | null;
  currency: string;
  net_cents: number;
  vat_cents: number;
  gross_cents: number;
  /** `"20"`, `"0"` or `"MIXED"`. */
  vat_rate: string | null;
  related_invoice_id: number | null;
  lines: VintedInvoiceLine[];
  vat_breakdown: VintedVatBreakdownRow[];
  /** Footer note frozen at issue time (`null` when the invoice had none). */
  notes: string | null;
  seller_snapshot: Record<string, unknown> | null;
  buyer_snapshot: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
}

export interface VintedInvoiceListResponse {
  items: VintedInvoice[];
  total: number;
  limit: number;
  offset: number;
}

export interface VintedInvoiceGenerateRequest {
  /** Let an order with **zero** items through the VAT-review hold. */
  include_unlinked?: boolean;
  /** Narrow the run to specific orders (the drawer's "Issue invoice" sends one id). */
  dotb_order_ids?: string[] | null;
}

export interface VintedGenerateSkip {
  dotb_order_id: string;
  reason: string;
}

export interface VintedInvoiceGenerateResponse {
  issued: VintedInvoice[];
  /** Credit notes the same run auto-issued for refunded/cancelled invoiced orders. */
  credit_notes: VintedInvoice[];
  skipped: VintedGenerateSkip[];
}

export interface VintedEvent {
  event_id: string;
  source: string;
  event_type: string;
  dotb_order_id: string | null;
  created_at: string | null;
  received_at: string;
  status: VintedEventStatus;
  attempts: number;
  processed_at: string | null;
  error: string | null;
}

export interface VintedSyncRun {
  id: number;
  trigger: VintedSyncTrigger;
  status: VintedSyncStatus;
  window_start: string | null;
  window_end: string | null;
  accounts_synced: number;
  orders_fetched: number;
  orders_created: number;
  orders_upserted: number;
  items_upserted: number;
  items_removed: number;
  products_linked: number;
  events_fetched: number;
  events_processed: number;
  events_ignored: number;
  events_failed: number;
  orders_cleared: number;
  invoices_issued: number;
  credit_notes_issued: number;
  dotb_calls: number;
  errors: string[];
  started_at: string;
  finished_at: string | null;
}

export interface VintedAccountListResponse {
  items: VintedAccount[];
}

export interface VintedOrderPage {
  items: VintedOrder[];
  total: number;
  limit: number;
  offset: number;
}

export interface VintedOrderDetail {
  order: VintedOrder;
  items: VintedOrderItem[];
  events: VintedEvent[];
  /** The order's invoice and the credit note that cancels it, when issued. */
  invoice: VintedInvoice | null;
  credit_note: VintedInvoice | null;
  /** `true` while the order waits for a VAT treatment (hold_unlinked_for_vat_review). */
  vat_review_hold: boolean;
}

export interface VintedEventPage {
  items: VintedEvent[];
  total: number;
  limit: number;
  offset: number;
}

export interface VintedSyncStatusResponse {
  configured: boolean;
  webhook_configured: boolean;
  write_enabled: boolean;
  direct_publish_enabled: boolean;
  base_url: string;
  scopes: string[];
  accounts: number;
  orders: number;
  by_lifecycle: Record<string, number>;
  events: number;
  events_pending: number;
  last_run: VintedSyncRun | null;
  invoices: number;
  credit_notes: number;
  invoicing_enabled: boolean;
}

export interface VintedSyncRequest {
  lookback_days?: number | null;
}

export interface VintedSyncResult {
  run_id: number | null;
  trigger: VintedSyncTrigger;
  status: VintedSyncStatus;
  window_start: string | null;
  window_end: string | null;
  dotb_calls: number;
  accounts_synced: number;
  orders_fetched: number;
  orders_created: number;
  orders_upserted: number;
  items_upserted: number;
  items_removed: number;
  products_linked: number;
  events_fetched: number;
  events_processed: number;
  events_ignored: number;
  events_failed: number;
  orders_cleared: number;
  invoices_issued: number;
  credit_notes_issued: number;
  /** Dispatch pick rows derived from the mirror by this run (0 extra Dotb calls). */
  dispatch_units_recorded: number;
  errors: string[];
  started_at: string | null;
  finished_at: string | null;
}


/* ------------------------------------------------------------------------- *
 * Vinted Phase 2A — cash-basis payout reconciliation, VAT summary and balance
 *
 * Every route is a **0 Dotb call** local read/write of SQLite: the bank CSV preview and the
 * match preview write nothing; `recordPayout` and `importBankCsv` only write the local ledger.
 * ------------------------------------------------------------------------- */

/** How a match proposal picked its orders (`EXACT` → `FIFO` → `SUBSET_SUM` → `UNMATCHED`). */
export type VintedPayoutStrategy = "EXACT" | "FIFO" | "SUBSET_SUM" | "UNMATCHED";

/** The adjustment types the Record-withdrawal and CSV-import dialogs offer. */
export type VintedAdjustmentType =
  | "PROMO_FEE"
  | "BUMP"
  | "WARDROBE_SPOTLIGHT"
  | "BALANCE_SPEND"
  | "OTHER";

/** Where an invoice's `tax_point_date` came from. */
export type VintedTaxPointSource = "PAYOUT" | "REFUND" | "ISSUED";

export interface VintedPayoutAdjustment {
  adjustment_type: string;
  description: string;
  /** Signed cents: positive adds to the withdrawal, negative deducts. */
  amount_cents: number;
  created_at: string;
}

export interface VintedPayoutAdjustmentInput {
  adjustment_type: VintedAdjustmentType;
  description?: string;
  amount_cents: number;
}

export interface VintedPayoutOrder {
  dotb_order_id: string;
  order_date: string | null;
  cleared_at: string | null;
  withdrawn_at: string | null;
  payout_cents: number;
  currency: string | null;
  lifecycle_state: VintedOrderLifecycle;
  invoice_number: string | null;
  tax_point_date: string | null;
  tax_point_source: string | null;
}

export interface VintedPayout {
  id: number;
  payout_date: string;
  amount_cents: number;
  currency: string;
  source: "CSV" | "MANUAL" | string;
  bank_reference: string | null;
  description: string | null;
  dotb_account_id: string | null;
  row_hash: string;
  allocated_orders_cents: number;
  adjustments_cents: number;
  difference_cents: number;
  reconciled: boolean;
  created_at: string;
  adjustments: VintedPayoutAdjustment[];
  orders: VintedPayoutOrder[];
}

export interface VintedPayoutPage {
  items: VintedPayout[];
  total: number;
  limit: number;
  offset: number;
}

export interface VintedMatchOrder {
  dotb_order_id: string;
  order_date: string | null;
  cleared_at: string | null;
  payout_cents: number;
  currency: string;
  lifecycle_state: VintedOrderLifecycle;
}

export interface VintedPayoutProposal {
  strategy: VintedPayoutStrategy;
  matched: VintedMatchOrder[];
  amount_cents: number;
  currency: string;
  allocated_orders_cents: number;
  adjustments_cents: number;
  difference_cents: number;
  reconciled: boolean;
  eligible_count: number;
  eligible_total_cents: number;
}

export interface VintedMatchPreviewRequest {
  payout_date: string;
  amount_cents: number;
  currency: string;
  account_id?: string | null;
}

export interface VintedMatchPreviewResponse {
  payout_date: string;
  currency: string;
  proposal: VintedPayoutProposal;
  eligible: VintedMatchOrder[];
}

export interface VintedPayoutCreatePayload {
  payout_date: string;
  amount_cents: number;
  currency: string;
  dotb_order_ids: string[];
  adjustments?: VintedPayoutAdjustmentInput[];
  account_id?: string | null;
  bank_reference?: string | null;
  description?: string | null;
}

export interface VintedBankCsvPreviewRow {
  row_index: number;
  payout_date: string;
  amount_cents: number;
  currency: string;
  reference: string;
  description: string;
  is_vinted_candidate: boolean;
  already_recorded: boolean;
  selected_by_default: boolean;
  proposal: VintedPayoutProposal;
}

export interface VintedBankCsvPreview {
  rows: VintedBankCsvPreviewRow[];
  total_rows: number;
  vinted_candidates: number;
  selected_count: number;
}

export interface VintedBankCsvImportRow {
  row_index: number;
  dotb_order_ids?: string[] | null;
  adjustments?: VintedPayoutAdjustmentInput[];
}

export interface VintedBankCsvImportPayload {
  csv: string;
  rows?: VintedBankCsvImportRow[] | null;
}

export interface VintedBankCsvImportResult {
  imported: VintedPayout[];
  skipped_existing: number;
  skipped_unmatched: number[];
  skipped_rows: number[];
}

export interface VintedBalanceRow {
  currency: string;
  pending_in_transit_cents: number;
  pending_delivered_hold_cents: number;
  unbatched_cleared_cents: number;
  withdrawn_cents: number;
  in_transit_orders: number;
  delivered_hold_orders: number;
  unbatched_cleared_orders: number;
}

export interface VintedBalanceResponse {
  currencies: VintedBalanceRow[];
}

export interface VintedVatRateRow {
  vat_rate: string;
  vat_rate_pct: number;
  vat_treatment: VintedVatTreatment;
  document_count: number;
  net_cents: number;
  vat_cents: number;
  gross_cents: number;
}

export interface VintedVatSummary {
  from_date: string | null;
  to_date: string | null;
  currency: string;
  rows: VintedVatRateRow[];
  document_count: number;
  invoice_count: number;
  credit_note_count: number;
  net_cents: number;
  vat_cents: number;
  gross_cents: number;
  pending_tax_point: number;
  estimated_tax_points: number;
  uninvoiced_cleared: number;
  currencies_available: string[];
}


/* ------------------------------------------------------------------------- *
 * Vinted Stage 2A/2B — the listing bridge: local drafts on Dotb pending items
 *
 * Every `listings…` route, `listingSettings`, `sellingAccount`, `listingPayload` and every
 * `taxonomy…` read is a **0 Dotb call** local read/write (the taxonomy reads are cached one
 * hour). The routes that spend Dotb calls are `pushListing` ("Prepare Dotb draft":
 * `POST /items` + one `POST /items/{id}/photos` per photo) and `deleteListing` (0 or 1 call).
 * Nothing here publishes: Stage 2B's schedule routes are gated by
 * `VINTED_DIRECT_PUBLISH_ENABLED` and are not wired into the UI.
 * ------------------------------------------------------------------------- */

/** How far one `vinted_listings` row has got towards being live on Vinted. */
export type VintedListingStatus =
  | "LOCAL"
  | "PENDING"
  | "VINTED_DRAFT"
  | "SCHEDULED"
  | "LIVE"
  | "ENDED"
  | "FAILED";

/** Where the row came from: created here (`LOCAL`) or read back from Dotb (`MIRROR`). */
export type VintedListingSource = "LOCAL" | "MIRROR";

/** One local photo and how much of it Dotb has (the photo set there is append-only). */
export interface VintedListingPhoto {
  photo_id: number;
  filename: string;
  sort_index: number;
  uploaded: boolean;
  missing_on_disk: boolean;
}

/** One catalog attribute's picked option ids — `{"code": "skirt_length", "ids": [392]}`. */
export interface VintedItemAttribute {
  code: string;
  ids: number[];
}

/** The measured parcel Vinted's shipping limits are checked against. */
export interface VintedParcelInput {
  dimensions: Record<string, number>;
  weight: number;
}

/** One `vinted_listings` row — the local record of a draft on its way to Vinted. */
export interface VintedListing {
  id: number;
  product_id: number | null;
  sku_code: string | null;
  dotb_account_id: string | null;
  dotb_item_id: string | null;
  vinted_id: number | null;
  source: VintedListingSource;
  status: VintedListingStatus;
  dotb_item_status: string | null;
  vinted_status: string | null;
  title: string | null;
  description: string | null;
  price_cents: number | null;
  currency: string | null;
  catalog_id: number | null;
  brand_id: number | null;
  brand_text: string | null;
  status_id: number | null;
  size_id: number | null;
  package_size_id: number | null;
  color_ids: number[];
  item_attributes: VintedItemAttribute[];
  model: Record<string, unknown> | null;
  parcel: VintedParcelInput | null;
  location: string | null;
  purchase_price_cents: number | null;
  photos_synced: number;
  photos_fingerprint: string | null;
  dotb_photos: Record<string, unknown>[];
  schedule_id: string | null;
  schedule_status: string | null;
  publish_wanted: boolean | null;
  publish_at: string | null;
  schedule_finished_at: string | null;
  schedule_error_code: string | null;
  schedule_error_detail: string | null;
  last_error: string | null;
  attempts: number;
  created_at: string;
  updated_at: string;
  last_synced_at: string;
  published_at: string | null;
  /** Filled by the route (never stored): still a Dotb pending item, so still editable. */
  editable: boolean;
  /** The ordered photos with their upload state (0 file reads, 0 Dotb calls). */
  photos: VintedListingPhoto[];
}

/**
 * Body for `POST /vinted/listings` — a **local** draft, 0 Dotb calls.
 *
 * The UI always sends `product_id`: the title, description, price, sku, brand, currency and
 * location are prefilled from that product server-side, and the photos are its active ones.
 */
export interface VintedListingCreatePayload {
  product_id: number;
  sku_code?: string | null;
  title?: string | null;
  description?: string | null;
  price_cents?: number | null;
  price?: string | null;
  currency?: string | null;
  catalog_id?: number | null;
  brand_id?: number | null;
  brand_text?: string | null;
  status_id?: number | null;
  size_id?: number | null;
  package_size_id?: number | null;
  color_ids?: number[];
  item_attributes?: VintedItemAttribute[];
  model?: Record<string, unknown> | null;
  parcel?: VintedParcelInput | null;
  location?: string | null;
  purchase_price_cents?: number | null;
}

/** Body for `PATCH /vinted/listings/{id}` — only the keys sent are changed. */
export interface VintedListingUpdatePayload {
  sku_code?: string | null;
  title?: string | null;
  description?: string | null;
  price_cents?: number | null;
  price?: string | null;
  currency?: string | null;
  catalog_id?: number | null;
  brand_id?: number | null;
  brand_text?: string | null;
  status_id?: number | null;
  size_id?: number | null;
  package_size_id?: number | null;
  color_ids?: number[] | null;
  item_attributes?: VintedItemAttribute[] | null;
  model?: Record<string, unknown> | null;
  parcel?: VintedParcelInput | null;
  location?: string | null;
  purchase_price_cents?: number | null;
}

export interface VintedListingListResponse {
  items: VintedListing[];
  total: number;
  limit: number;
  offset: number;
}

/** `GET /vinted/listings/{id}/payload` — the exact body a push would send (0 calls). */
export interface VintedListingPreviewResponse {
  listing_id: number;
  payload: Record<string, unknown>;
}

/** The result of "Prepare Dotb draft" — a pending item, never a publish. */
export interface VintedListingPushResponse {
  listing: VintedListing;
  dotb_item_id: string | null;
  created: boolean;
  photos_uploaded: number;
  photos_total: number;
  dotb_calls: number;
}

/** `DELETE /vinted/listings/{id}` — the row is gone and the pending item with it. */
export interface VintedListingDeleteResponse {
  listing_id: number;
  dotb_item_id: string | null;
  deleted_on_dotb: boolean;
  dotb_calls: number;
}


/** An account plus whether it is opted in as a selling account. */
export interface VintedSellingAccount {
  dotb_account_id: string;
  login: string | null;
  country: string | null;
  is_selling: boolean;
  is_default_selling: boolean;
}

/** `GET /vinted/selling-account` — every account with the lock's current state. */
export interface VintedSellingAccountListResponse {
  items: VintedSellingAccount[];
  configured: boolean;
  selling_account_id: string | null;
  country: string;
  currency: string;
}

/** `PUT /vinted/selling-account` — opt an account in (or out) as the selling account. */
export interface VintedSellingAccountUpdatePayload {
  dotb_account_id: string;
  is_selling?: boolean;
  is_default?: boolean;
}

/** `GET /vinted/listing-settings` — the stored `vinted.listing` document. */
export interface VintedListingSettingsResponse {
  document: Record<string, unknown>;
  max_photos: number;
  title_max_chars: number;
  description_max_chars: number;
  country: string;
  currency: string;
}

/** `PUT /vinted/listing-settings` — any subset of the `vinted.listing` keys. */
export interface VintedListingSettingsUpdatePayload {
  selling_account_id?: string | null;
  country?: string | null;
  currency?: string | null;
  default_catalog_id?: number | null;
  default_status_id?: number | null;
  default_package_size_id?: number | null;
  max_photos?: number | null;
  title_max_chars?: number | null;
  description_max_chars?: number | null;
  publish_spacing_min_minutes?: number | null;
  publish_spacing_max_minutes?: number | null;
  publish_window_start_hour?: number | null;
  publish_window_end_hour?: number | null;
  publish_timezone?: string | null;
  max_publishes_per_day?: number | null;
  min_lead_minutes?: number | null;
}

/** One Vinted catalog node (`GET /catalogs`) — the tree arrives nested in `children`. */
export interface VintedCatalog {
  id: number;
  title: string | null;
  parent_id: number | null;
  is_root: boolean | null;
  children: VintedCatalog[];
}

export interface VintedCatalogListResponse {
  country: string | null;
  cached: boolean;
  items: VintedCatalog[];
}

/** One pickable option of a catalog list (condition, size, package size, attribute value). */
export interface VintedCatalogOption {
  id: number;
  title: string | null;
}

export interface VintedPackageSizeOption extends VintedCatalogOption {
  standard?: boolean;
}

/** One catalog attribute and its pickable options (`{"code": "skirt_length", …}`). */
export interface VintedCatalogAttribute {
  code: string;
  title: string | null;
  options: VintedCatalogOption[];
}

/** `GET /vinted/taxonomy/catalogs/{id}/options` — conditions, sizes, attributes, limits. */
export interface VintedCatalogOptionsResponse {
  catalog_id: number;
  country: string | null;
  conditions: VintedCatalogOption[];
  sizes: VintedCatalogOption[];
  package_sizes: VintedPackageSizeOption[];
  item_attributes: VintedCatalogAttribute[];
  parcel_measurements: Record<string, unknown> | null;
  /** The documented default picks for this catalog (`package_size_id` …). */
  defaults: Record<string, unknown>;
}

export interface VintedBrand {
  id: number;
  title: string | null;
}

/** `GET /vinted/taxonomy/brands?q=` — the brand search results (cached one hour). */
export interface VintedBrandListResponse {
  q: string;
  cached: boolean;
  items: VintedBrand[];
}

export interface VintedColor {
  id: number;
  title: string | null;
  hex: string | null;
  code: string | null;
}

/** `GET /vinted/taxonomy/colors` — every Vinted color for the country (cached one hour). */
export interface VintedColorListResponse {
  country: string | null;
  cached: boolean;
  items: VintedColor[];
}