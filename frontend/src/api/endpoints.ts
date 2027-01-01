/**
 * Typed endpoint helpers for the business modules.
 *
 * `client.ts` covers the system routes; everything below is grouped per module so the
 * pages never build URLs by hand. PDF routes return absolute URLs for direct links.
 */

import { API_BASE_URL, request, requestBinary } from "./client";
import type {
  AdBatchAction,
  AdBatchResponse,
  AdRateAssignPayload,
  AiGeneration,
  AiJob,
  AllowOrphanResponse,
  BatchActionResponse,
  BackupRunResponse,
  BackupStatusResponse,
  BinAssignPayload,
  BinAssignResponse,
  CampaignEnsureRequest,
  CampaignMutationResponse,
  DispatchBulkResult,
  DispatchChannel,
  DispatchPickResult,
  DispatchQueue,
  DispatchStageFilter,
  DispatchStageResult,
  DispatchUnpickResult,
  DispatchVintedRefreshResult,
  FinancesPayoutDetail,
  FinancesPayoutPage,
  FinancesSummary,
  FinancesSyncEstimate,
  FinancesSyncRequest,
  FinancesSyncResult,
  GenerateResponse,
  IngestStatusResponse,
  IngestionRun,
  IngestionRunFilesResponse,
  IngestionRunPage,
  LayoutsResponse,
  LocationSyncResponse,
  MissingAiIdsResponse,
  OrphanAssignRequest,
  OrphanAssignResponse,
  OrphanDeleteResponse,
  OrphanListResponse,
  Photo,
  PhotoCropBox,
  PhotoDeleteResponse,
  PhotoMutationResponse,
  PhotoRotateDegrees,
  PostagePresetAssignPayload,
  ProductActionResponse,
  ProductCategoryResponse,
  ProductDeleteResponse,
  ProductDetail,
  ProductPage,
  ProductPhotosResponse,
  ProductStatus,
  ProductUpdatePayload,
  ReviewQueueResponse,
  ScanResponse,
  Sku,
  SkuBatch,
  SkuBatchCreatePayload,
  SkuBatchDetail,
  SkuBatchPage,
  SkuBatchVoidResult,
  SkuDetail,
  SkuLabelPrintPayload,
  SkuPage,
  SkuStatus,
  InventoryAdResponse,
  InventoryDetail,
  InventoryEditResponse,
  InventoryEndResponse,
  InventoryPage,
  InventoryRefreshEstimate,
  InventoryRefreshRequest,
  InventoryRefreshResponse,
  InventoryReopenRequest,
  InventoryReopenResponse,
  InventorySort,
  InventoryState,
  InventorySyncEstimate,
  InventorySyncRequest,
  InventorySyncResponse,
  InventoryUpdatePayload,
  SyncChangeList,
  SyncChangeResolveAction,
  SyncChangeResolveResponse,
  SyncRunDetail,
  SyncRunPage,
  AspectSyncResponse,
  CategorySyncResponse,
  EbayAspectListResponse,
  EbayAuthStatus,
  EbayCategorySearchResponse,
  EbayCompsLink,
  EbayCompsSnapshot,
  EbayConditionListResponse,
  EbayPolicyListResponse,
  EbayPostagePresetListResponse,
  EbayTokenRefresh,
  MarginBreakdown,
  MarginDefaults,
  MarginDefaultsUpdate,
  MarginQuoteRequest,
  PolicySyncResponse,
  PromotedListings,
  PromotedListingsUpdate,
  PublishEstimate,
  PublishItem,
  PublishRunDetail,
  PublishRunPage,
  PublishRunRequest,
  PublishTarget,
  SeoRulesResponse,
  SettingEntry,
  SettingsListResponse,
  StatusHistoryEntry,
  StorageTestResponse,
  WatcherStatus,
  XeroAccountsResponse,
  XeroAuthorizeResponse,
  XeroKind,
  XeroPreviewResponse,
  XeroPushResponse,
  XeroStatusResponse,
  XeroUnlinkResponse,
  VintedAccountListResponse,
  VintedBalanceResponse,
  VintedBankCsvImportPayload,
  VintedBankCsvImportResult,
  VintedBankCsvPreview,
  VintedBrandListResponse,
  VintedCatalogListResponse,
  VintedCatalogOptionsResponse,
  VintedColorListResponse,
  VintedEventPage,
  VintedEventStatus,
  VintedInvoice,
  VintedInvoiceDocType,
  VintedInvoiceGenerateRequest,
  VintedInvoiceGenerateResponse,
  VintedInvoiceListResponse,
  VintedListing,
  VintedListingCreatePayload,
  VintedListingDeleteResponse,
  VintedListingListResponse,
  VintedListingPreviewResponse,
  VintedListingPushResponse,
  VintedListingSettingsResponse,
  VintedListingSettingsUpdatePayload,
  VintedListingStatus,
  VintedListingUpdatePayload,
  VintedMatchPreviewRequest,
  VintedMatchPreviewResponse,
  VintedOrderDetail,
  VintedOrderItem,
  VintedOrderLifecycle,
  VintedOrderPage,
  VintedPayout,
  VintedPayoutCreatePayload,
  VintedPayoutPage,
  VintedSellingAccountListResponse,
  VintedSellingAccountUpdatePayload,
  VintedSyncRequest,
  VintedSyncResult,
  VintedSyncStatusResponse,
  VintedVatSummary,
  VintedVatTreatment,
} from "./types";

interface PageQuery {
  page?: number;
  pageSize?: number;
}

interface SkuQuery extends PageQuery {
  status?: SkuStatus | "ALL";
  q?: string;
  batchId?: number;
}

function queryString(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === "") continue;
    search.set(key, String(value));
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

export const skuApi = {
  layouts: (): Promise<LayoutsResponse> => request<LayoutsResponse>("/skus/layouts"),

  createBatch: (payload: SkuBatchCreatePayload): Promise<SkuBatchDetail> =>
    request<SkuBatchDetail>("/skus/batches", { method: "POST", body: payload }),

  listBatches: ({ page = 1, pageSize = 20 }: PageQuery = {}): Promise<SkuBatchPage> =>
    request<SkuBatchPage>(`/skus/batches${queryString({ page, page_size: pageSize })}`),

  getBatch: (batchId: number): Promise<SkuBatchDetail> =>
    request<SkuBatchDetail>(`/skus/batches/${batchId}`),

  regenerateBatch: (batchId: number): Promise<SkuBatchDetail> =>
    request<SkuBatchDetail>(`/skus/batches/${batchId}/regenerate`, { method: "POST" }),

  voidUnassigned: (batchId: number): Promise<SkuBatchVoidResult> =>
    request<SkuBatchVoidResult>(`/skus/batches/${batchId}/void-unassigned`, {
      method: "POST",
    }),

  listSkus: ({
    page = 1,
    pageSize = 25,
    status = "ALL",
    q,
    batchId,
  }: SkuQuery = {}): Promise<SkuPage> =>
    request<SkuPage>(
      `/skus${queryString({
        page,
        page_size: pageSize,
        status: status === "ALL" ? undefined : status,
        q,
        batch_id: batchId,
      })}`,
    ),

  getSku: (code: string): Promise<SkuDetail> =>
    request<SkuDetail>(`/skus/${encodeURIComponent(code)}`),

  voidSku: (code: string): Promise<Sku> =>
    request<Sku>(`/skus/${encodeURIComponent(code)}/void`, { method: "POST" }),

  /** Direct link used by the "Download PDF" buttons. */
  labelSheetUrl: (batch: Pick<SkuBatch, "id">): string =>
    `${API_BASE_URL}/skus/batches/${batch.id}/label-sheet.pdf`,

  /**
   * Direct link used by every "label" anchor. `copies` repeats the same sized page, so a
   * plain `<a target="_blank">` prints N labels with no blob plumbing at all.
   */
  singleLabelUrl: (code: string, qrSizeMm = 20, copies = 1): string =>
    `${API_BASE_URL}/skus/${encodeURIComponent(code)}/label.pdf${queryString({
      qr_size_mm: qrSizeMm,
      copies: copies > 1 ? copies : undefined,
    })}`,

  /**
   * On-demand label PDF for an explicit list of codes (`POST /skus/labels.pdf`).
   *
   * Returns the bytes rather than a URL: the request carries a body (per-code copies, layout),
   * which a link cannot. Nothing is minted or cached server-side — it is a reprint.
   */
  printLabels: (payload: SkuLabelPrintPayload): Promise<Blob> =>
    requestBinary("/skus/labels.pdf", { method: "POST", body: payload }),
};

/** Prefix stripped from server-relative URLs before `API_BASE_URL` is prepended. */
const API_PREFIX_PATH = "/api/v1";

/**
 * Make a server-relative media URL (`/api/v1/media/photos/1?size=thumb`) absolute so it
 * can be used as an `<img src>`, honouring a custom `VITE_API_BASE_URL`.
 */
export function absoluteMediaUrl(path: string): string {
  if (/^https?:\/\//i.test(path)) return path;
  const suffix = path.startsWith(API_PREFIX_PATH) ? path.slice(API_PREFIX_PATH.length) : path;
  return `${API_BASE_URL}${suffix.startsWith("/") ? suffix : `/${suffix}`}`;
}

export type PhotoSize = "thumb" | "full";

/** A scan reads and moves many files, so it gets a much longer budget than a CRUD call. */
const SCAN_TIMEOUT_MS = 180_000;

export const ingestApi = {
  /** One-shot scan of `data/inbox`. A dry run reports counters without writing anything. */
  scan: (dryRun = false): Promise<ScanResponse> =>
    request<ScanResponse>("/ingest/scan", {
      method: "POST",
      body: { dry_run: dryRun },
      timeoutMs: SCAN_TIMEOUT_MS,
    }),

  status: (): Promise<IngestStatusResponse> => request<IngestStatusResponse>("/ingest/status"),

  startWatcher: (): Promise<WatcherStatus> =>
    request<WatcherStatus>("/ingest/watcher/start", { method: "POST" }),

  stopWatcher: (): Promise<WatcherStatus> =>
    request<WatcherStatus>("/ingest/watcher/stop", { method: "POST" }),

  listRuns: ({ page = 1, pageSize = 20 }: PageQuery = {}): Promise<IngestionRunPage> =>
    request<IngestionRunPage>(`/ingest/runs${queryString({ page, page_size: pageSize })}`),

  getRun: (runId: number): Promise<IngestionRun> => request<IngestionRun>(`/ingest/runs/${runId}`),

  /**
   * One run's audit trail with `duplicate` lines matched against the database: which photo a
   * skipped file collided with, where it sits now, and whether "Allow to orphans" may act.
   */
  runFiles: (runId: number): Promise<IngestionRunFilesResponse> =>
    request<IngestionRunFilesResponse>(`/ingest/runs/${runId}/files`),

  /**
   * Park the photo a skipped duplicate collides with in the orphan tray.
   *
   * `confirmArchived` is required by the server when the photo still sits on an `ARCHIVED`
   * product; live listings are refused outright.
   */
  allowOrphan: (
    runId: number,
    fileIndex: number,
    confirmArchived = false,
  ): Promise<AllowOrphanResponse> =>
    request<AllowOrphanResponse>(
      `/ingest/runs/${runId}/files/${fileIndex}/allow-orphan` +
        queryString({ confirm_archived: confirmArchived ? "true" : undefined }),
      { method: "POST" },
    ),
  listOrphans: (limit = 100): Promise<OrphanListResponse> =>
    request<OrphanListResponse>(`/ingest/orphans${queryString({ limit })}`),

  assignOrphan: (photoId: number, payload: OrphanAssignRequest): Promise<OrphanAssignResponse> =>
    request<OrphanAssignResponse>(`/ingest/orphans/${photoId}/assign`, {
      method: "POST",
      body: payload,
    }),

  /** Delete one parked orphan: its row plus archive copy, thumbnail and vision copy. */
  deleteOrphan: (photoId: number): Promise<OrphanDeleteResponse> =>
    request<OrphanDeleteResponse>(`/ingest/orphans/${photoId}`, { method: "DELETE" }),

  /** Delete the selected orphans all-or-nothing: one non-orphan id rejects the whole batch. */
  bulkDeleteOrphans: (photoIds: number[]): Promise<OrphanDeleteResponse> =>
    request<OrphanDeleteResponse>("/ingest/orphans/bulk-delete", {
      method: "POST",
      body: { photo_ids: photoIds },
    }),

  /** Delete every parked orphan (the whole tray, not just the loaded page). */
  clearOrphans: (): Promise<OrphanDeleteResponse> =>
    request<OrphanDeleteResponse>("/ingest/orphans", { method: "DELETE" }),

  /** Absolute `<img src>` for a photo row (thumbnail, or the full archive copy). */
  photoUrl: (photo: Photo, size: PhotoSize = "thumb"): string =>
    absoluteMediaUrl(size === "thumb" ? photo.thumbnail_url : photo.image_url),
};

/** Queue filters the page control bar exposes (`ALL` omits the status parameter). */
export interface ProductListQuery extends PageQuery {
  status?: ProductStatus | "ALL";
  q?: string;
  storageBin?: string;
  hasBin?: boolean;
  hasAi?: boolean;
  sort?: "oldest" | "newest" | "updated" | "title" | "price";
}

export const productApi = {
  /** Filtered product list. Omitting `status` hides archived stock. */
  list: ({
    page = 1,
    pageSize = 25,
    status = "ALL",
    q,
    storageBin,
    hasBin,
    hasAi,
    sort = "oldest",
  }: ProductListQuery = {}): Promise<ProductPage> =>
    request<ProductPage>(
      `/products${queryString({
        page,
        page_size: pageSize,
        status: status === "ALL" ? undefined : status,
        q,
        storage_bin: storageBin,
        has_bin: hasBin === undefined ? undefined : String(hasBin),
        has_ai: hasAi === undefined ? undefined : String(hasAi),
        sort,
      })}`,
    ),

  /** Distinct storage bins in natural shelf order (local read, 0 eBay calls). */
  bins: (): Promise<string[]> => request<string[]>("/products/bins"),

  /** Bulk put-away/relocation: set (or clear with `null`) the bin on many products. */
  assignBins: (payload: BinAssignPayload): Promise<BinAssignResponse> =>
    request<BinAssignResponse>("/products/bins/assign", { method: "POST", body: payload }),

  /** Batch postage class: set (or clear with `null`) the preset on many products. */
  assignPostagePreset: (
    payload: PostagePresetAssignPayload,
  ): Promise<BatchActionResponse> =>
    request<BatchActionResponse>("/products/postage-preset/assign", {
      method: "POST",
      body: payload,
    }),

  /** Batch Promoted Listings ad rate: set (or clear with `null`) the override on many items. */
  assignAdRate: (payload: AdRateAssignPayload): Promise<BatchActionResponse> =>
    request<BatchActionResponse>("/products/ad-rate/assign", { method: "POST", body: payload }),

  /** Batch approve drafts; each SKU comes back succeeded, skipped or failed with a reason. */
  approveBatch: (productIds: number[]): Promise<BatchActionResponse> =>
    request<BatchActionResponse>("/products/approve-batch", {
      method: "POST",
      body: { product_ids: productIds },
    }),

  /** Full draft: every column, ordered photos, excluded photos, latest AI attempt. */
  get: (productId: number): Promise<ProductDetail> =>
    request<ProductDetail>(`/products/${productId}`),

  /** Partial edit; returns the refreshed draft. */
  update: (productId: number, payload: ProductUpdatePayload): Promise<ProductDetail> =>
    request<ProductDetail>(`/products/${productId}`, { method: "PATCH", body: payload }),

  /** FIFO drafts plus the sidebar counts. */
  reviewQueue: ({ page = 1, pageSize = 25 }: PageQuery = {}): Promise<ReviewQueueResponse> =>
    request<ReviewQueueResponse>(
      `/review-queue${queryString({ page, page_size: pageSize })}`,
    ),

  /**
   * Every DRAFT product without AI copy, oldest first and across all pages — the selection
   * behind the sidebar's "Generate AI for all missing drafts" button.
   */
  missingAiIds: (): Promise<MissingAiIdsResponse> =>
    request<MissingAiIdsResponse>("/products/missing-ai/ids"),

  /** Replace the whole order; index 0 becomes the primary image. */
  reorderPhotos: (productId: number, photoIds: number[]): Promise<ProductPhotosResponse> =>
    request<ProductPhotosResponse>(`/products/${productId}/photos/order`, {
      method: "PUT",
      body: { photo_ids: photoIds },
    }),

  excludePhoto: (productId: number, photoId: number): Promise<PhotoMutationResponse> =>
    request<PhotoMutationResponse>(`/products/${productId}/photos/${photoId}/exclude`, {
      method: "POST",
    }),

  restorePhoto: (productId: number, photoId: number): Promise<PhotoMutationResponse> =>
    request<PhotoMutationResponse>(`/products/${productId}/photos/${photoId}/restore`, {
      method: "POST",
    }),

  /** Rotate the processed pixels clockwise; bumps the photo revision (new media URL). */
  rotatePhoto: (
    productId: number,
    photoId: number,
    degrees: PhotoRotateDegrees,
  ): Promise<PhotoMutationResponse> =>
    request<PhotoMutationResponse>(`/products/${productId}/photos/${photoId}/rotate`, {
      method: "POST",
      body: { degrees },
    }),

  /** Crop the processed pixels to a pixel box of the current image. */
  cropPhoto: (
    productId: number,
    photoId: number,
    box: PhotoCropBox,
  ): Promise<PhotoMutationResponse> =>
    request<PhotoMutationResponse>(`/products/${productId}/photos/${photoId}/crop`, {
      method: "POST",
      body: box,
    }),

  /** Delete the row and its local files; returns the refreshed photo set. */
  deletePhoto: (productId: number, photoId: number): Promise<PhotoDeleteResponse> =>
    request<PhotoDeleteResponse>(`/products/${productId}/photos/${photoId}`, {
      method: "DELETE",
    }),

  approve: (productId: number): Promise<ProductActionResponse> =>
    request<ProductActionResponse>(`/products/${productId}/approve`, { method: "POST" }),

  unapprove: (productId: number): Promise<ProductActionResponse> =>
    request<ProductActionResponse>(`/products/${productId}/unapprove`, { method: "POST" }),

  archive: (productId: number): Promise<ProductActionResponse> =>
    request<ProductActionResponse>(`/products/${productId}/archive`, { method: "POST" }),

  /**
   * Hard-delete a DRAFT: its rows, its local photo files, and the SKU it was holding.
   *
   * The SKU goes back to GENERATED so the printed label can be scanned again. Refused with a
   * 409 unless the product is a DRAFT that eBay and Vinted have not seen.
   */
  deleteDraft: (productId: number): Promise<ProductDeleteResponse> =>
    request<ProductDeleteResponse>(`/products/${productId}`, { method: "DELETE" }),

  history: (productId: number): Promise<StatusHistoryEntry[]> =>
    request<StatusHistoryEntry[]>(`/products/${productId}/history`),

  /**
   * Draft (or re-roll) the listing copy.
   *
   * `force` travels in both the URL (the form PLAN.md documents, so a plain link can reroll)
   * and the JSON body (what this backend reads), which keeps the call correct either way.
   *
   * `refreshFacts` is the billed escape hatch for facts that are cached but wrong: it re-reads
   * the label and re-verifies the product facts (two extra provider calls). `force` alone only
   * re-rolls the prose from the facts already cached.
   */
  generate: (
    productId: number,
    force = false,
    refreshFacts = false,
  ): Promise<GenerateResponse> => {
    const params = new URLSearchParams();
    if (force) params.set("force", "true");
    if (refreshFacts) params.set("refresh_facts", "true");
    const query = params.toString();
    return request<GenerateResponse>(
      `/products/${productId}/generate${query ? `?${query}` : ""}`,
      {
        method: "POST",
        body: { force, refresh_facts: refreshFacts },
        timeoutMs: 180_000,
      },
    );
  },

  /**
   * Apply an eBay-suggested category chip (or a typed leaf id) as the **manual** category.
   *
   * Marks `category_source: "manual"` (AI grounding never overwrites it), filters the draft's
   * item specifics to the new leaf's cached aspects + Brand/MPN, warms the leaf's aspects and
   * condition grades (≤ 1 call each) and maps an existing condition onto the new category.
   */
  setCategory: (
    productId: number,
    categoryId: string,
    categoryName?: string | null,
    categoryPath?: string | null,
  ): Promise<ProductCategoryResponse> =>
    request<ProductCategoryResponse>(`/products/${productId}/category`, {
      method: "POST",
      body: {
        category_id: categoryId,
        category_name: categoryName ?? null,
        category_path: categoryPath ?? null,
      },
    }),

  generations: (productId: number): Promise<AiGeneration[]> =>
    request<AiGeneration[]>(`/products/${productId}/generations`),

  /** Roll the product back to an older successful draft. */
  applyGeneration: (productId: number, generationId: number): Promise<unknown> =>
    request<unknown>(`/products/${productId}/generations/${generationId}/apply`, {
      method: "POST",
    }),

  /** Bulk generation; poll `job` until the status is terminal. */
  createJob: (productIds: number[], force = false): Promise<AiJob> =>
    request<AiJob>("/ai/jobs", { method: "POST", body: { product_ids: productIds, force } }),

  job: (jobId: string): Promise<AiJob> => request<AiJob>(`/ai/jobs/${encodeURIComponent(jobId)}`),

  /** Absolute `<img src>` for a product photo (Step 5 never needs a signed URL). */
  photoUrl: (photo: Photo, size: PhotoSize = "full"): string =>
    absoluteMediaUrl(size === "thumb" ? photo.thumbnail_url : photo.image_url),

  /**
   * Same URL, built from an id alone (queue rows only carry `primary_photo_id`).
   *
   * `version` is the row's `primary_photo_version` — `{revision}-{sha256[:12]}`. Photo ids
   * are recycled once a draft is deleted, so without the content version a reused id keeps
   * the old `src`, and the browser paints the deleted photo's bytes from cache.
   */
  photoUrlById: (photoId: number, size: PhotoSize = "thumb", version?: string | null): string =>
    absoluteMediaUrl(
      `${API_PREFIX_PATH}/media/photos/${photoId}?size=${size}${version ? `&v=${version}` : ""}`,
    ),
};

/** A run can legitimately take a while (3 bulk calls × chunks), so it gets a longer budget. */
const PUBLISH_TIMEOUT_MS = 180_000;

/** Inventory reads are local; a sync walks eBay feeds, so it gets the long budget too. */
const INVENTORY_SYNC_TIMEOUT_MS = 180_000;

/** Queue filters the inventory table exposes (`ALL` omits the state parameter). */
export interface InventoryListQuery extends PageQuery {
  q?: string;
  state?: InventoryState | "ALL";
  storageBin?: string;
  hasBin?: boolean;
  /** Only `LIVE` listings at least this many days stale (a server-side filter). */
  staleDays?: number;
  /** Only rows whose Seller Hub copy drifted from the local listing (or only rows in step). */
  hasDrift?: boolean;
  sort?: InventorySort;
}

/**
 * Live listing management (`/api/v1/inventory`).
 *
 * The price/quantity cells call `update` with one field, which the backend turns into exactly
 * one `bulkUpdatePriceQuantity` call; the drawer's full save adds the copy fields and costs two
 * (inventory item + offer). Each response reports `ebay_calls` so the UI can show the cost.
 */
export const inventoryApi = {
  list: ({
    page = 1,
    pageSize = 25,
    q,
    state = "ALL",
    storageBin,
    hasBin,
    staleDays,
    hasDrift,
    sort = "updated",
  }: InventoryListQuery = {}): Promise<InventoryPage> =>
    request<InventoryPage>(
      `/inventory${queryString({
        page,
        page_size: pageSize,
        q,
        state: state === "ALL" ? undefined : state,
        storage_bin: storageBin,
        has_bin: hasBin === undefined ? undefined : String(hasBin),
        stale_days: staleDays,
        has_drift: hasDrift === undefined ? undefined : String(hasDrift),
        sort,
      })}`,
    ),

  get: (productId: number): Promise<InventoryDetail> =>
    request<InventoryDetail>(`/inventory/${productId}`),

  /** Partial edit; the response says how many eBay calls it spent and what changed. */
  update: (productId: number, payload: InventoryUpdatePayload): Promise<InventoryEditResponse> =>
    request<InventoryEditResponse>(`/inventory/${productId}`, {
      method: "PATCH",
      body: payload,
      timeoutMs: 60_000,
    }),

  /**
   * Reconcile listings with eBay — the catalogue, a selected batch or one row.
   *
   * A catalogue run is one page per 100 items + one offer lookup per app-linked SKU (+ orders
   * unless `include_orders` is false). Row/selected sync passes `include_orders: false`, so it
   * costs 2 calls per listing instead of 3.
   */
  sync: (payload: InventorySyncRequest = {}): Promise<InventorySyncResponse> =>
    request<InventorySyncResponse>("/inventory/sync", {
      method: "POST",
      body: payload,
      timeoutMs: INVENTORY_SYNC_TIMEOUT_MS,
    }),

  /** Price a sync before running it — **0 eBay calls**. */
  estimateSync: (payload: InventorySyncRequest = {}): Promise<InventorySyncEstimate> =>
    request<InventorySyncEstimate>("/inventory/sync/estimate", {
      method: "POST",
      body: payload,
      timeoutMs: 30_000,
    }),

  /** Recent sync runs (local read, 0 eBay calls). */
  runs: ({ page = 1, pageSize = 10 }: PageQuery = {}): Promise<SyncRunPage> =>
    request<SyncRunPage>(`/inventory/sync/runs${queryString({ page, page_size: pageSize })}`),

  /** One run plus the change rows it wrote (local read, 0 eBay calls). */
  run: (runId: number): Promise<SyncRunDetail> =>
    request<SyncRunDetail>(`/inventory/sync/runs/${runId}`),

  /** Reconcile one listing (2 calls, or 3 with the orders page). */
  syncOne: (
    productId: number,
    payload: InventorySyncRequest = {},
  ): Promise<InventorySyncResponse> =>
    request<InventorySyncResponse>(`/inventory/${productId}/sync`, {
      method: "POST",
      body: payload,
      timeoutMs: 60_000,
    }),

  /** One product's Seller Hub change ledger (local read, 0 eBay calls). */
  changes: (productId: number): Promise<SyncChangeList> =>
    request<SyncChangeList>(`/inventory/${productId}/changes`),

  /** Settle one open change: acknowledge, pull locally, push local or mark ended. */
  resolveChange: (
    changeId: number,
    action: SyncChangeResolveAction,
  ): Promise<SyncChangeResolveResponse> =>
    request<SyncChangeResolveResponse>(`/inventory/changes/${changeId}/resolve`, {
      method: "POST",
      body: { action },
      timeoutMs: 60_000,
    }),

  /** End a live listing: one `withdraw` call, then the row is marked ENDED. */
  endListing: (productId: number): Promise<InventoryEndResponse> =>
    request<InventoryEndResponse>(`/inventory/${productId}/end`, {
      method: "POST",
      timeoutMs: 60_000,
    }),

  /**
   * Reopen an ENDED listing as a draft — **0 eBay calls**.
   *
   * The withdraw left the offer on eBay, so the reopen is local: the dead listing id is archived
   * into `previous_listing_id`, the offer id is kept, and the product goes back to `DRAFT` for
   * review. The next publish run PUTs that same offer and returns a new listing id.
   * `reset_category` also clears the category pick so AI can re-ground it.
   */
  reopenListing: (
    productId: number,
    payload: InventoryReopenRequest = {},
  ): Promise<InventoryReopenResponse> =>
    request<InventoryReopenResponse>(`/inventory/${productId}/reopen`, {
      method: "POST",
      body: payload,
      timeoutMs: 60_000,
    }),

  /**
   * Price a stale-stock refresh — **0 eBay calls**, so the dialog can re-quote on every edit.
   *
   * The plan is `withdraw 1 + reprice (0|1) + publish ⌈N/25⌉ (+ ad ⌈promoted/25⌉)` per item, and
   * the execute call spends exactly the number this returns.
   */
  estimateRefresh: (payload: InventoryRefreshRequest): Promise<InventoryRefreshEstimate> =>
    request<InventoryRefreshEstimate>("/inventory/refresh/estimate", {
      method: "POST",
      body: payload,
      timeoutMs: 30_000,
    }),

  /**
   * End & recreate: withdraw the offer, `PUT` the new price, republish the same offer.
   *
   * Withdrawing takes the listing down immediately, so the dialog confirms first. A failure after
   * the withdraw leaves the row `ENDED` and resumable (`refresh_pending`), never half-live.
   */
  refresh: (payload: InventoryRefreshRequest): Promise<InventoryRefreshResponse> =>
    request<InventoryRefreshResponse>("/inventory/refresh", {
      method: "POST",
      body: payload,
      timeoutMs: INVENTORY_SYNC_TIMEOUT_MS,
    }),

  /** Apply the item's resolved Promoted Listings rate — one counted eBay call. */
  applyAd: (productId: number): Promise<InventoryAdResponse> =>
    request<InventoryAdResponse>(`/inventory/${productId}/ad`, {
      method: "POST",
      timeoutMs: 60_000,
    }),

  /** Remove the listing's Promoted Listings ad — one counted eBay call. */
  removeAd: (productId: number): Promise<InventoryAdResponse> =>
    request<InventoryAdResponse>(`/inventory/${productId}/ad`, {
      method: "DELETE",
      timeoutMs: 60_000,
    }),

  /** Read the listing's ad back from eBay — one counted call. */
  syncAd: (productId: number): Promise<InventoryAdResponse> =>
    request<InventoryAdResponse>(`/inventory/${productId}/ads/sync`, {
      method: "POST",
      timeoutMs: 60_000,
    }),
};

/**
 * Unified dispatch queue (Phase 2B) — one pick list across eBay and Vinted.
 *
 * Every helper here is a 0-call local read or write: `refreshVinted` re-derives the Vinted rows
 * from the local mirror and never triggers a Dotb sync (that stays `vintedApi.sync`).
 */
export const dispatchApi = {
  /** `GET /dispatch` — the queue, its counts and the unlinked Vinted warning lines. */
  list: ({
    channel,
    stage = "ACTIVE",
    limit,
    signal,
  }: {
    channel?: DispatchChannel;
    /** `ACTIVE` (default) is every parcel not yet dispatched; `ALL` is the whole history. */
    stage?: DispatchStageFilter;
    limit?: number;
    signal?: AbortSignal;
  } = {}): Promise<DispatchQueue> =>
    request<DispatchQueue>(
      `/dispatch${queryString({
        channel,
        stage: stage === "ACTIVE" ? undefined : stage,
        limit,
      })}`,
      { signal },
    ),

  /** Stamp one pick as pulled (idempotent, local, never touches stock). */
  pick: (unitId: number): Promise<DispatchPickResult> =>
    request<DispatchPickResult>(`/dispatch/${unitId}/pick`, { method: "POST" }),

  /** Undo a mis-tap: put the row back on the list (idempotent, local). */
  unpick: (unitId: number): Promise<DispatchUnpickResult> =>
    request<DispatchUnpickResult>(`/dispatch/${unitId}/unpick`, { method: "POST" }),

  /** Stamp the pack moment; the row stays on screen with its Dispatched action. */
  pack: (unitId: number): Promise<DispatchStageResult> =>
    request<DispatchStageResult>(`/dispatch/${unitId}/pack`, { method: "POST" }),

  /** Undo a pack — back to Picked (idempotent, local). */
  unpack: (unitId: number): Promise<DispatchStageResult> =>
    request<DispatchStageResult>(`/dispatch/${unitId}/unpack`, { method: "POST" }),

  /** Stamp the dispatch moment — the parcel left (idempotent, local, 0 calls). */
  dispatchUnit: (unitId: number): Promise<DispatchStageResult> =>
    request<DispatchStageResult>(`/dispatch/${unitId}/dispatch`, { method: "POST" }),

  /** Undo a dispatch — back to Packed (idempotent, local). */
  undispatch: (unitId: number): Promise<DispatchStageResult> =>
    request<DispatchStageResult>(`/dispatch/${unitId}/undispatch`, { method: "POST" }),

  /**
   * Dispatch every packed parcel in one tap (idempotent, local, 0 network calls).
   *
   * Only `PACKED` rows move; `without_label` says how many went out with no label on record.
   */
  packedDispatch: (channel?: DispatchChannel): Promise<DispatchBulkResult> =>
    request<DispatchBulkResult>(
      `/dispatch/packed/dispatch${queryString({ channel })}`,
      { method: "POST" },
    ),

  /** Re-derive the Vinted pick rows from the local mirror — 0 Dotb calls. */
  refreshVinted: (): Promise<DispatchVintedRefreshResult> =>
    request<DispatchVintedRefreshResult>("/dispatch/vinted/refresh", { method: "POST" }),
};

/** Publishing (Module 5). Estimates and run reads are local; a run is what spends calls. */
export const publishApi = {
  /** Local arithmetic: `3 × ⌈N/25⌉` eBay calls plus one R2 PUT per uncached photo. */
  estimate: (target: PublishTarget, signal?: AbortSignal): Promise<PublishEstimate> =>
    request<PublishEstimate>("/publish/estimate", {
      method: "POST",
      body: { product_ids: target.product_ids ?? [], all_approved: target.all_approved ?? false },
      signal,
    }),

  /** Plans a run and executes it in the background; poll `run()` for progress. */
  start: (payload: PublishRunRequest): Promise<PublishRunDetail> =>
    request<PublishRunDetail>("/publish/run", {
      method: "POST",
      body: {
        product_ids: payload.product_ids ?? [],
        all_approved: payload.all_approved ?? false,
        dry_run: payload.dry_run ?? false,
        wait: payload.wait ?? false,
        trigger: payload.trigger ?? "UI",
      },
      timeoutMs: PUBLISH_TIMEOUT_MS,
    }),

  runs: ({ page = 1, pageSize = 10 }: PageQuery = {}): Promise<PublishRunPage> =>
    request<PublishRunPage>(`/publish/runs${queryString({ page, page_size: pageSize })}`),

  run: (runId: number): Promise<PublishRunDetail> =>
    request<PublishRunDetail>(`/publish/runs/${runId}`),

  items: (runId: number): Promise<PublishItem[]> =>
    request<PublishItem[]>(`/publish/runs/${runId}/items`),

  retryFailed: (runId: number, wait = false): Promise<PublishRunDetail> =>
    request<PublishRunDetail>(`/publish/runs/${runId}/retry-failed`, {
      method: "POST",
      body: { wait },
      timeoutMs: PUBLISH_TIMEOUT_MS,
    }),

  publishProduct: (productId: number, wait = true): Promise<PublishRunDetail> =>
    request<PublishRunDetail>(
      `/products/${productId}/publish${queryString({ wait: wait ? "true" : "false" })}`,
      { method: "POST", timeoutMs: PUBLISH_TIMEOUT_MS },
    ),
};

/** eBay cache and auth (Module 5, PLAN.md §4.7). Reads are free; syncs spend calls. */
export const ebayApi = {
  authStatus: (signal?: AbortSignal): Promise<EbayAuthStatus> =>
    request<EbayAuthStatus>("/ebay/auth/status", { signal }),

  refreshToken: (): Promise<EbayTokenRefresh> =>
    request<EbayTokenRefresh>("/ebay/auth/refresh", { method: "POST", timeoutMs: 30_000 }),

  policies: (): Promise<EbayPolicyListResponse> =>
    request<EbayPolicyListResponse>("/ebay/policies"),

  syncPolicies: (): Promise<PolicySyncResponse> =>
    request<PolicySyncResponse>("/ebay/sync/policies", { method: "POST", timeoutMs: 60_000 }),

  /** Create/find the inventory location an offer points at (1–2 calls). */
  syncLocation: (): Promise<LocationSyncResponse> =>
    request<LocationSyncResponse>("/ebay/sync/location", { method: "POST", timeoutMs: 60_000 }),

  syncCategories: (treeId?: string): Promise<CategorySyncResponse> =>
    request<CategorySyncResponse>("/ebay/sync/categories", {
      method: "POST",
      body: treeId ? { tree_id: treeId } : {},
      timeoutMs: 180_000,
    }),

  syncAspects: (categoryIds: string[], treeId?: string): Promise<AspectSyncResponse> =>
    request<AspectSyncResponse>("/ebay/sync/aspects", {
      method: "POST",
      body: { category_ids: categoryIds, tree_id: treeId },
      timeoutMs: 120_000,
    }),

  /** Cached category search for the review picker (0 eBay calls). */
  searchCategories: (
    q: string,
    { limit = 20, leafOnly = true, signal }: { limit?: number; leafOnly?: boolean; signal?: AbortSignal } = {},
  ): Promise<EbayCategorySearchResponse> =>
    request<EbayCategorySearchResponse>(
      `/ebay/categories${queryString({
        q,
        limit,
        leaf_only: leafOnly ? "true" : undefined,
      })}`,
      { signal, timeoutMs: 8_000 },
    ),

  /**
   * The item specifics eBay publishes for one leaf category (cached server-side).
   *
   * `refresh` re-fetches from eBay instead of answering from the cache — the escape hatch for a
   * `SELECTION_ONLY` list that went stale. The review and inventory editors call this as soon as
   * a leaf category is picked, and the backend then validates aspects locally at publish time.
   */
  aspects: (
    categoryId: string,
    { refresh = false, signal }: { refresh?: boolean; signal?: AbortSignal } = {},
  ): Promise<EbayAspectListResponse> =>
    request<EbayAspectListResponse>(
      `/ebay/categories/${encodeURIComponent(categoryId)}/aspects${
        refresh ? "?refresh=true" : ""
      }`,
      { signal, timeoutMs: 60_000 },
    ),

  /**
   * The grades eBay actually accepts in one leaf category (Sell Metadata).
   *
   * Costs at most one eBay call per category — the backend caches the answer — and the review
   * UI calls it as soon as a leaf category is picked, so publishing then validates locally.
   */
  conditions: (
    categoryId: string,
    { refresh = false, signal }: { refresh?: boolean; signal?: AbortSignal } = {},
  ): Promise<EbayConditionListResponse> =>
    request<EbayConditionListResponse>(
      `/ebay/categories/${encodeURIComponent(categoryId)}/conditions${
        refresh ? "?refresh=true" : ""
      }`,
      { signal, timeoutMs: 20_000 },
    ),

  /**
   * The parcel classes a listing can ship under (`ebay.postage_presets`, 0 eBay calls).
   *
   * Served from `app_settings`, so both editors get the same four built-ins plus any classes
   * the owner added — and a preset whose policy id is blank still resolves, to the account
   * default. No credentials are needed, which is why the dropdowns may call it on mount.
   */
  postagePresets: (signal?: AbortSignal): Promise<EbayPostagePresetListResponse> =>
    request<EbayPostagePresetListResponse>("/ebay/postage-presets", {
      signal,
      timeoutMs: 8_000,
    }),

  /**
   * eBay UK's sold/completed search for one product — **0 eBay calls**.
   *
   * Sold prices are partner-only (Marketplace Insights), so the free, always-current answer is
   * a link into eBay's own archive. `query` is an optional owner-typed override: the server
   * normalises it and falls back to the generated phrase (brand + opening title words) when it is
   * omitted or blank. `url` is `null` when there is nothing to search for.
   */
  compsLink: (
    productId: number,
    { query, signal }: { query?: string; signal?: AbortSignal } = {},
  ): Promise<EbayCompsLink> =>
    request<EbayCompsLink>(`/ebay/comps/link${queryString({ product_id: productId, q: query })}`, {
      signal,
      timeoutMs: 8_000,
    }),

  /**
   * Active asking prices for one product — **exactly 1 Browse call**, only when asked.
   *
   * Browse is Limited Release, so a refused call comes back `available: false` with eBay's
   * reason instead of an error: the sold link in the same response still answers the question.
   * `query` overrides the search phrase for both the Browse call and the returned sold link.
   */
  comps: (
    productId: number,
    { limit = 20, query, signal }: { limit?: number; query?: string; signal?: AbortSignal } = {},
  ): Promise<EbayCompsSnapshot> =>
    request<EbayCompsSnapshot>(`/ebay/comps${queryString({ product_id: productId, limit })}`, {
      method: "POST",
      body: query === undefined ? undefined : { query },
      signal,
      timeoutMs: 30_000,
    }),
};

/**
 * Promoted Listings Standard (P6). Every ad action is `⌈N/25⌉` eBay calls and says so in the
 * response; reading or saving the campaign link is local (0 calls).
 */
export const marketingApi = {
  /** `GET /marketing/campaign` — the stored link and auto-advertise switch (0 calls). */
  campaign: (signal?: AbortSignal): Promise<PromotedListings> =>
    request<PromotedListings>("/marketing/campaign", { signal }),

  /** `PUT /marketing/campaign` — local settings only (0 calls). */
  updateCampaign: (payload: PromotedListingsUpdate): Promise<PromotedListings> =>
    request<PromotedListings>("/marketing/campaign", { method: "PUT", body: payload }),

  /** Verify, find by name or create the campaign (1–3 calls). */
  ensureCampaign: (payload: CampaignEnsureRequest = {}): Promise<CampaignMutationResponse> =>
    request<CampaignMutationResponse>("/marketing/campaign/ensure", {
      method: "POST",
      body: payload,
      timeoutMs: 60_000,
    }),

  /** Confirm a campaign exists and store its status (1 call). */
  verifyCampaign: (campaignId?: string): Promise<CampaignMutationResponse> =>
    request<CampaignMutationResponse>("/marketing/campaign/verify", {
      method: "POST",
      body: campaignId ? { campaign_id: campaignId } : {},
      timeoutMs: 60_000,
    }),

  /** Read the ads behind these listings back from eBay (⌈N/25⌉ calls). */
  syncAds: (productIds: number[]): Promise<AdBatchResponse> =>
    request<AdBatchResponse>("/marketing/ads/sync", {
      method: "POST",
      body: { product_ids: productIds },
      timeoutMs: 60_000,
    }),

  /** Apply or remove ads for these listings (⌈N/25⌉ calls). */
  ads: (productIds: number[], action: AdBatchAction): Promise<AdBatchResponse> =>
    request<AdBatchResponse>("/marketing/ads", {
      method: "POST",
      body: { product_ids: productIds, action },
      timeoutMs: 60_000,
    }),
};

/** The SEO rule set that drives the vision prompt and the post-generation checks. */
export const aiApi = {
  rules: (signal?: AbortSignal): Promise<SeoRulesResponse> =>
    request<SeoRulesResponse>("/ai/rules", { signal }),

  updateRules: (rules: Record<string, unknown>): Promise<SeoRulesResponse> =>
    request<SeoRulesResponse>("/ai/rules", { method: "PUT", body: { rules } }),
};

/**
 * UK margin assumptions and the live quote (P5) — every route is 0 eBay calls.
 *
 * The rates are *assumptions* (eBay's final value fee varies by category and seller type), so
 * they live in `pricing.margin_defaults` and are edited on the Settings page.
 */
export const pricingApi = {
  defaults: (signal?: AbortSignal): Promise<MarginDefaults> =>
    request<MarginDefaults>("/pricing/defaults", { signal }),

  update: (payload: MarginDefaultsUpdate): Promise<MarginDefaults> =>
    request<MarginDefaults>("/pricing/defaults", { method: "PUT", body: payload }),

  /** Price one item without saving anything — the preview beside the price field. */
  quote: (payload: MarginQuoteRequest, signal?: AbortSignal): Promise<MarginBreakdown> =>
    request<MarginBreakdown>("/pricing/quote", {
      method: "POST",
      body: payload,
      signal,
      timeoutMs: 8_000,
    }),
};

/**
 * eBay Finances (P9) — payouts and their fee breakdown.
 *
 * Reading is always **0 eBay calls**: `summary`, `payouts`, `payout` and `exportCsvUrl` serve
 * the local mirror. `POST /finances/sync/estimate` is local too and prices the sync (3 calls
 * minimum); `POST /finances/sync` spends what it quotes. `payout(refresh: true)` is the one
 * read that spends a call (1) to re-read one payout's bank metadata.
 */
export const financesApi = {
  /** `POST /finances/sync/estimate` — price a sync before spending it (0 calls). */
  estimateSync: (
    payload: FinancesSyncRequest = {},
    signal?: AbortSignal,
  ): Promise<FinancesSyncEstimate> =>
    request<FinancesSyncEstimate>("/finances/sync/estimate", {
      method: "POST",
      body: payload,
      signal,
      timeoutMs: 8_000,
    }),

  /** `POST /finances/sync` — fetch payouts, transactions and the funds summary (3+ calls). */
  sync: (payload: FinancesSyncRequest = {}): Promise<FinancesSyncResult> =>
    request<FinancesSyncResult>("/finances/sync", {
      method: "POST",
      body: payload,
      timeoutMs: 120_000,
    }),

  /** `GET /finances/summary` — portfolio totals, VAT, COGS and cached funds (0 calls). */
  summary: (days?: number, signal?: AbortSignal): Promise<FinancesSummary> =>
    request<FinancesSummary>(`/finances/summary${queryString({ days })}`, {
      signal,
      timeoutMs: 15_000,
    }),

  /** `GET /finances/payouts` — one page of payouts with their breakdowns (0 calls). */
  payouts: (
    {
      days,
      limit,
      offset,
      signal,
    }: { days?: number; limit?: number; offset?: number; signal?: AbortSignal } = {},
  ): Promise<FinancesPayoutPage> =>
    request<FinancesPayoutPage>(`/finances/payouts${queryString({ days, limit, offset })}`, {
      signal,
    }),

  /** `GET /finances/payouts/{id}` — breakdown + transactions (0 calls; refresh = 1 call). */
  payout: (
    payoutId: string,
    { refresh = false, signal }: { refresh?: boolean; signal?: AbortSignal } = {},
  ): Promise<FinancesPayoutDetail> =>
    request<FinancesPayoutDetail>(
      `/finances/payouts/${encodeURIComponent(payoutId)}${
        refresh ? queryString({ refresh: "true" }) : ""
      }`,
      { signal, timeoutMs: refresh ? 30_000 : 15_000 },
    ),

  /** Absolute URL of `GET /finances/payouts/{id}/export.csv` (0 calls, direct download). */
  exportCsvUrl: (payoutId: string): string =>
    `${API_BASE_URL}/finances/payouts/${encodeURIComponent(payoutId)}/export.csv`,
};

/** App settings and the R2 health check (PLAN.md §4.8). */
export const settingsApi = {
  list: (): Promise<SettingsListResponse> => request<SettingsListResponse>("/settings"),

  update: (key: string, value: Record<string, unknown>): Promise<SettingEntry> =>
    request<SettingEntry>(`/settings/${encodeURIComponent(key)}`, {
      method: "PUT",
      body: { value },
    }),

  testStorage: (): Promise<StorageTestResponse> =>
    request<StorageTestResponse>("/settings/storage/test", {
      method: "POST",
      timeoutMs: 30_000,
    }),
};

/** Daily SQLite backups to the private R2 bucket (roadmap P2-11). */
export const backupApi = {
  /** `GET /backups/status` — configuration, schedule and recent attempts (0 calls). */
  status: (signal?: AbortSignal): Promise<BackupStatusResponse> =>
    request<BackupStatusResponse>("/backups/status", { signal }),

  /** `POST /backups/run` — snapshot and upload now, even when the schedule is paused. */
  runNow: (): Promise<BackupRunResponse> =>
    request<BackupRunResponse>("/backups/run", {
      method: "POST",
      timeoutMs: 120_000,
    }),
};



/**
 * Xero (P2-9) — direct, manual-only, dormant by default.
 *
 * `status`, `authorize`, `unlink` and the payout `preview`/`stage` routes cost **0 Xero
 * calls**. `accounts` is the explicit verify/load button (2 calls: Accounts + TaxRates) and
 * `push` is the only write path — it reports `xero_calls` and is refused with a typed 409
 * while `XERO_PUSH_ENABLED=false`, nothing is connected, the mapping is unverified, the
 * payout does not reconcile or Xero already has a document for the payout.
 */
export const xeroApi = {
  /** `GET /xero/status` — configuration, connection and the LMB40-LMB49 mapping (0 calls). */
  status: (signal?: AbortSignal): Promise<XeroStatusResponse> =>
    request<XeroStatusResponse>("/xero/status", { signal }),

  /** `GET /xero/authorize` — the Xero login URL for the Connect button (0 calls). */
  authorize: (): Promise<XeroAuthorizeResponse> =>
    request<XeroAuthorizeResponse>("/xero/authorize"),

  /** `DELETE /xero/connection` — forget the linked organisation (local only, 0 calls). */
  unlink: (): Promise<XeroUnlinkResponse> =>
    request<XeroUnlinkResponse>("/xero/connection", { method: "DELETE" }),

  /** `GET /xero/accounts` — load the COA + tax rates and check every LMB slot (2 calls). */
  accounts: (): Promise<XeroAccountsResponse> =>
    request<XeroAccountsResponse>("/xero/accounts", { timeoutMs: 30_000 }),

  /** `POST /finances/payouts/{id}/xero/preview` — the exact documents a push would send (0). */
  preview: (payoutId: string, kind: XeroKind = "payout"): Promise<XeroPreviewResponse> =>
    request<XeroPreviewResponse>(
      `/finances/payouts/${encodeURIComponent(payoutId)}/xero/preview`,
      { method: "POST", body: { kind } },
    ),

  /** `POST /finances/payouts/{id}/xero/stage` — save the payload(s) locally (0 calls). */
  stage: (payoutId: string, kind: XeroKind = "payout"): Promise<XeroPushResponse> =>
    request<XeroPushResponse>(`/finances/payouts/${encodeURIComponent(payoutId)}/xero/stage`, {
      method: "POST",
      body: { kind },
    }),

  /** `POST /finances/payouts/{id}/xero/push` — the only write path (spends what it needs). */
  push: (payoutId: string, kind: XeroKind = "payout"): Promise<XeroPushResponse> =>
    request<XeroPushResponse>(`/finances/payouts/${encodeURIComponent(payoutId)}/xero/push`, {
      method: "POST",
      body: { kind },
      timeoutMs: 120_000,
    }),

  /** `POST /finances/payouts/{id}/xero/attach-csv` — retry just the CSV attachment (1 call). */
  attachCsv: (payoutId: string): Promise<XeroPushResponse> =>
    request<XeroPushResponse>(
      `/finances/payouts/${encodeURIComponent(payoutId)}/xero/attach-csv`,
      { method: "POST", timeoutMs: 60_000 },
    ),
};

/**
 * Vinted via Dotb (P2-12) — the read-only mirror, the local invoicing ledger and the
 * Phase 2A cash-basis payout ledger.
 *
 * `accounts`, `status`, `orders`, `order`, `events`, every `invoices…` helper and every
 * Phase 2A helper (`balance`, `payouts`, `payout`, `matchPreview`, `recordPayout`,
 * `previewBankCsv`, `importBankCsv`, `vatSummary`) are **0 Dotb calls** local reads/writes of
 * SQLite. `sync` is the one route that reads Dotb (accounts, orders, one refresh per
 * new/changed order, events) and reports `dotb_calls`.
 *
 * The Stage 2A helpers at the bottom of this object are the exception to the read-only story:
 * `pushListing` ("Prepare Dotb draft") creates a Dotb **pending** item plus its photos and
 * `deleteListing` drops it again. Neither publishes anything, and every write method on the
 * provider still refuses while `VINTED_WRITE_ENABLED=false`.
 */
export const vintedApi = {
  /** `GET /vinted/accounts` — mirrored Vinted accounts (0 calls). */
  accounts: (signal?: AbortSignal): Promise<VintedAccountListResponse> =>
    request<VintedAccountListResponse>("/vinted/accounts", { signal }),

  /** `GET /vinted/sync/status` — configuration, counts and the last run (0 calls). */
  status: (signal?: AbortSignal): Promise<VintedSyncStatusResponse> =>
    request<VintedSyncStatusResponse>("/vinted/sync/status", { signal }),

  /** `POST /vinted/sync` — mirror accounts, orders, items and events from Dotb. */
  sync: (payload: VintedSyncRequest = {}): Promise<VintedSyncResult> =>
    request<VintedSyncResult>("/vinted/sync", {
      method: "POST",
      body: payload,
      timeoutMs: 120_000,
    }),

  /** `GET /vinted/orders` — one page of mirrored orders, newest first (0 calls). */
  orders: (
    {
      lifecycle,
      status,
      accountId,
      from,
      to,
      q,
      limit,
      offset,
      signal,
    }: {
      lifecycle?: VintedOrderLifecycle;
      status?: string;
      accountId?: string;
      from?: string;
      to?: string;
      q?: string;
      limit?: number;
      offset?: number;
      signal?: AbortSignal;
    } = {},
  ): Promise<VintedOrderPage> =>
    request<VintedOrderPage>(
      `/vinted/orders${queryString({
        lifecycle_state: lifecycle,
        status,
        account_id: accountId,
        from,
        to,
        q,
        limit,
        offset,
      })}`,
      { signal },
    ),

  /** `GET /vinted/orders/{id}` — one order with its items and events (0 calls). */
  order: (orderId: string, signal?: AbortSignal): Promise<VintedOrderDetail> =>
    request<VintedOrderDetail>(`/vinted/orders/${encodeURIComponent(orderId)}`, { signal }),

  /** `GET /vinted/events` — mirrored Dotb events, newest first (0 calls). */
  events: (
    {
      status,
      eventType,
      limit,
      offset,
      signal,
    }: {
      status?: VintedEventStatus;
      eventType?: string;
      limit?: number;
      offset?: number;
      signal?: AbortSignal;
    } = {},
  ): Promise<VintedEventPage> =>
    request<VintedEventPage>(
      `/vinted/events${queryString({
        status,
        event_type: eventType,
        limit,
        offset,
      })}`,
      { signal },
    ),

  /** `GET /vinted/invoices` — issued invoices and credit notes, newest first (0 calls). */
  invoices: (
    {
      docType,
      orderId,
      limit,
      offset,
      signal,
    }: {
      docType?: VintedInvoiceDocType;
      orderId?: string;
      limit?: number;
      offset?: number;
      signal?: AbortSignal;
    } = {},
  ): Promise<VintedInvoiceListResponse> =>
    request<VintedInvoiceListResponse>(
      `/vinted/invoices${queryString({
        doc_type: docType,
        dotb_order_id: orderId,
        limit,
        offset,
      })}`,
      { signal },
    ),

  /** `GET /vinted/invoices/{invoice_number}` — one document with its frozen lines (0 calls). */
  invoice: (invoiceNumber: string, signal?: AbortSignal): Promise<VintedInvoice> =>
    request<VintedInvoice>(`/vinted/invoices/${encodeURIComponent(invoiceNumber)}`, {
      signal,
    }),

  /** Absolute URL of `GET /vinted/invoices/{invoice_number}/pdf` (direct link, 0 calls). */
  invoicePdfUrl: (invoiceNumber: string): string =>
    `${API_BASE_URL}/vinted/invoices/${encodeURIComponent(invoiceNumber)}/pdf`,

  /** `POST /vinted/invoices/generate` — issue the due invoices (local ledger, 0 calls). */
  generateInvoices: (
    payload: VintedInvoiceGenerateRequest = {},
  ): Promise<VintedInvoiceGenerateResponse> =>
    request<VintedInvoiceGenerateResponse>("/vinted/invoices/generate", {
      method: "POST",
      body: payload,
    }),

  /** `POST /vinted/invoices/{invoice_number}/credit-note` — credit one invoice (0 calls). */
  creditInvoice: (invoiceNumber: string): Promise<VintedInvoice> =>
    request<VintedInvoice>(
      `/vinted/invoices/${encodeURIComponent(invoiceNumber)}/credit-note`,
      { method: "POST" },
    ),

  /**
   * `PATCH /vinted/orders/{order}/items/{item}` — set (or clear, with `null`) the line's
   * VAT treatment override. A 409 once the order has an invoice (the snapshot is immutable).
   */
  setItemVatTreatment: (
    orderId: string,
    itemId: string,
    treatment: VintedVatTreatment | null,
  ): Promise<VintedOrderItem> =>
    request<VintedOrderItem>(
      `/vinted/orders/${encodeURIComponent(orderId)}/items/${encodeURIComponent(itemId)}`,
      { method: "PATCH", body: { vat_treatment_override: treatment } },
    ),

  /** `GET /vinted/balance` — per-currency in-transit / hold / unbatched-cleared (0 calls). */
  balance: (signal?: AbortSignal): Promise<VintedBalanceResponse> =>
    request<VintedBalanceResponse>("/vinted/balance", { signal }),

  /** `GET /vinted/payouts` — recorded withdrawals, newest first (0 calls). */
  payouts: (
    { limit, offset, signal }: { limit?: number; offset?: number; signal?: AbortSignal } = {},
  ): Promise<VintedPayoutPage> =>
    request<VintedPayoutPage>(`/vinted/payouts${queryString({ limit, offset })}`, { signal }),

  /** `GET /vinted/payouts/{id}` — one withdrawal with its orders and adjustments (0 calls). */
  payout: (payoutId: number, signal?: AbortSignal): Promise<VintedPayout> =>
    request<VintedPayout>(`/vinted/payouts/${payoutId}`, { signal }),

  /** Absolute URL of `GET /vinted/payouts/{id}/export.csv` (0 calls, direct download). */
  payoutCsvUrl: (payoutId: number): string => `${API_BASE_URL}/vinted/payouts/${payoutId}/export.csv`,

  /** `POST /vinted/payouts/match-preview` — the proposal for a withdrawal (0 writes). */
  matchPreview: (payload: VintedMatchPreviewRequest): Promise<VintedMatchPreviewResponse> =>
    request<VintedMatchPreviewResponse>("/vinted/payouts/match-preview", {
      method: "POST",
      body: payload,
    }),

  /** `POST /vinted/payouts` — record a manual withdrawal (local ledger, 0 Dotb calls). */
  recordPayout: (payload: VintedPayoutCreatePayload): Promise<VintedPayout> =>
    request<VintedPayout>("/vinted/payouts", { method: "POST", body: payload }),

  /** `POST /vinted/payouts/import/preview` — parse a bank CSV against the orders (0 writes). */
  previewBankCsv: (csv: string): Promise<VintedBankCsvPreview> =>
    request<VintedBankCsvPreview>("/vinted/payouts/import/preview", {
      method: "POST",
      body: { csv },
    }),

  /** `POST /vinted/payouts/import` — record the confirmed statement lines (0 Dotb calls). */
  importBankCsv: (payload: VintedBankCsvImportPayload): Promise<VintedBankCsvImportResult> =>
    request<VintedBankCsvImportResult>("/vinted/payouts/import", {
      method: "POST",
      body: payload,
    }),

  /** `GET /vinted/vat-summary` — cash-basis VAT by rate for one currency and window (0 calls). */
  vatSummary: (
    {
      from,
      to,
      currency,
      signal,
    }: { from?: string; to?: string; currency?: string; signal?: AbortSignal } = {},
  ): Promise<VintedVatSummary> =>
    request<VintedVatSummary>(
      `/vinted/vat-summary${queryString({ from, to, currency })}`,
      { signal },
    ),

  // ------------------------------------------------------------------------- //
  // Stage 2A — the selling-account lock, the listing settings, the drafts and
  // the taxonomy reads. Everything here is a 0 Dotb call local read/write
  // except `pushListing` ("Prepare Dotb draft") and `deleteListing` (≤ 1 call).
  // Stage 2B's `…/schedule` routes are gated and deliberately not exposed.
  // ------------------------------------------------------------------------- //

  /** `GET /vinted/selling-account` — which account drafts are created on (0 calls). */
  sellingAccount: (signal?: AbortSignal): Promise<VintedSellingAccountListResponse> =>
    request<VintedSellingAccountListResponse>("/vinted/selling-account", { signal }),

  /** `PUT /vinted/selling-account` — opt an account in (or out) as the selling one (0 calls). */
  setSellingAccount: (
    payload: VintedSellingAccountUpdatePayload,
  ): Promise<VintedSellingAccountListResponse> =>
    request<VintedSellingAccountListResponse>("/vinted/selling-account", {
      method: "PUT",
      body: payload,
    }),

  /** `GET /vinted/listing-settings` — the `vinted.listing` document (0 calls). */
  listingSettings: (signal?: AbortSignal): Promise<VintedListingSettingsResponse> =>
    request<VintedListingSettingsResponse>("/vinted/listing-settings", { signal }),

  /** `PUT /vinted/listing-settings` — update any subset of the document (0 calls). */
  updateListingSettings: (
    payload: VintedListingSettingsUpdatePayload,
  ): Promise<VintedListingSettingsResponse> =>
    request<VintedListingSettingsResponse>("/vinted/listing-settings", {
      method: "PUT",
      body: payload,
    }),

  /** `GET /vinted/listings` — one page of drafts with their Dotb status (0 calls). */
  listings: (
    {
      status,
      productId,
      q,
      limit,
      offset,
      signal,
    }: {
      status?: VintedListingStatus;
      productId?: number;
      q?: string;
      limit?: number;
      offset?: number;
      signal?: AbortSignal;
    } = {},
  ): Promise<VintedListingListResponse> =>
    request<VintedListingListResponse>(
      `/vinted/listings${queryString({
        status,
        product_id: productId,
        q,
        limit,
        offset,
      })}`,
      { signal },
    ),

  /** `POST /vinted/listings` — create a **local** draft for a product (0 calls). */
  createListing: (payload: VintedListingCreatePayload): Promise<VintedListing> =>
    request<VintedListing>("/vinted/listings", { method: "POST", body: payload }),

  /** `GET /vinted/listings/{id}` — one row with its photo state (0 calls). */
  listing: (listingId: number, signal?: AbortSignal): Promise<VintedListing> =>
    request<VintedListing>(`/vinted/listings/${listingId}`, { signal }),

  /** `PATCH /vinted/listings/{id}` — edit the local draft (0 calls). */
  updateListing: (
    listingId: number,
    payload: VintedListingUpdatePayload,
  ): Promise<VintedListing> =>
    request<VintedListing>(`/vinted/listings/${listingId}`, { method: "PATCH", body: payload }),

  /** `DELETE /vinted/listings/{id}` — the row and its Dotb pending item (≤ 1 call). */
  deleteListing: (listingId: number): Promise<VintedListingDeleteResponse> =>
    request<VintedListingDeleteResponse>(`/vinted/listings/${listingId}`, { method: "DELETE" }),

  /** `GET /vinted/listings/{id}/payload` — the exact `POST /items` body (0 calls). */
  listingPayload: (listingId: number): Promise<VintedListingPreviewResponse> =>
    request<VintedListingPreviewResponse>(`/vinted/listings/${listingId}/payload`),

  /** `POST /vinted/listings/{id}/push` — "Prepare Dotb draft": a pending item, never a publish. */
  pushListing: (listingId: number): Promise<VintedListingPushResponse> =>
    request<VintedListingPushResponse>(`/vinted/listings/${listingId}/push`, {
      method: "POST",
      timeoutMs: 120_000,
    }),

  /** `POST /vinted/listings/{id}/photos` — upload the photos Dotb lacks (1 call each). */
  uploadListingPhotos: (listingId: number): Promise<VintedListingPushResponse> =>
    request<VintedListingPushResponse>(`/vinted/listings/${listingId}/photos`, {
      method: "POST",
      timeoutMs: 120_000,
    }),

  /** `GET /vinted/taxonomy/catalogs` — the catalog tree for the country (cached 1 hour). */
  taxonomyCatalogs: (country?: string, signal?: AbortSignal): Promise<VintedCatalogListResponse> =>
    request<VintedCatalogListResponse>(`/vinted/taxonomy/catalogs${queryString({ country })}`, {
      signal,
    }),

  /** `GET /vinted/taxonomy/catalogs/{id}/options` — conditions, sizes, attributes (cached). */
  catalogOptions: (
    catalogId: number,
    country?: string,
    signal?: AbortSignal,
  ): Promise<VintedCatalogOptionsResponse> =>
    request<VintedCatalogOptionsResponse>(
      `/vinted/taxonomy/catalogs/${catalogId}/options${queryString({ country })}`,
      { signal },
    ),

  /** `GET /vinted/taxonomy/brands?q=` — brand search (cached 1 hour; blank costs nothing). */
  taxonomyBrands: (q: string, signal?: AbortSignal): Promise<VintedBrandListResponse> =>
    request<VintedBrandListResponse>(`/vinted/taxonomy/brands${queryString({ q })}`, { signal }),

  /** `GET /vinted/taxonomy/colors` — every Vinted color for the country (cached 1 hour). */
  taxonomyColors: (country?: string, signal?: AbortSignal): Promise<VintedColorListResponse> =>
    request<VintedColorListResponse>(`/vinted/taxonomy/colors${queryString({ country })}`, {
      signal,
    }),
};
