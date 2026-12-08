/**
 * Typed endpoint helpers for the business modules.
 *
 * `client.ts` covers the system routes; everything below is grouped per module so the
 * pages never build URLs by hand. PDF routes return absolute URLs for direct links.
 */

import { API_BASE_URL, request } from "./client";
import type {
  AiGeneration,
  AiJob,
  GenerateResponse,
  IngestStatusResponse,
  IngestionRun,
  IngestionRunPage,
  LayoutsResponse,
  OrphanAssignRequest,
  OrphanAssignResponse,
  OrphanListResponse,
  Photo,
  PhotoMutationResponse,
  ProductActionResponse,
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
  SkuPage,
  SkuStatus,
  StatusHistoryEntry,
  WatcherStatus,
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

  singleLabelUrl: (code: string, qrSizeMm = 20): string =>
    `${API_BASE_URL}/skus/${encodeURIComponent(code)}/label.pdf?qr_size_mm=${qrSizeMm}`,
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

  listOrphans: (limit = 100): Promise<OrphanListResponse> =>
    request<OrphanListResponse>(`/ingest/orphans${queryString({ limit })}`),

  assignOrphan: (photoId: number, payload: OrphanAssignRequest): Promise<OrphanAssignResponse> =>
    request<OrphanAssignResponse>(`/ingest/orphans/${photoId}/assign`, {
      method: "POST",
      body: payload,
    }),

  /** Absolute `<img src>` for a photo row (thumbnail, or the full archive copy). */
  photoUrl: (photo: Photo, size: PhotoSize = "thumb"): string =>
    absoluteMediaUrl(size === "thumb" ? photo.thumbnail_url : photo.image_url),
};

/** Queue filters the page control bar exposes (`ALL` omits the status parameter). */
export interface ProductListQuery extends PageQuery {
  status?: ProductStatus | "ALL";
  q?: string;
  storageBin?: string;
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
        has_ai: hasAi === undefined ? undefined : String(hasAi),
        sort,
      })}`,
    ),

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

  approve: (productId: number): Promise<ProductActionResponse> =>
    request<ProductActionResponse>(`/products/${productId}/approve`, { method: "POST" }),

  unapprove: (productId: number): Promise<ProductActionResponse> =>
    request<ProductActionResponse>(`/products/${productId}/unapprove`, { method: "POST" }),

  archive: (productId: number): Promise<ProductActionResponse> =>
    request<ProductActionResponse>(`/products/${productId}/archive`, { method: "POST" }),

  history: (productId: number): Promise<StatusHistoryEntry[]> =>
    request<StatusHistoryEntry[]>(`/products/${productId}/history`),

  /**
   * Draft (or re-roll) the listing copy.
   *
   * `force` travels in both the URL (the form PLAN.md documents, so a plain link can reroll)
   * and the JSON body (what this backend reads), which keeps the call correct either way.
   */
  generate: (productId: number, force = false): Promise<GenerateResponse> =>
    request<GenerateResponse>(
      `/products/${productId}/generate${force ? "?force=true" : ""}`,
      {
        method: "POST",
        body: { force },
        timeoutMs: 120_000,
      },
    ),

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

  /** Same URL, built from an id alone (queue rows only carry `primary_photo_id`). */
  photoUrlById: (photoId: number, size: PhotoSize = "thumb"): string =>
    absoluteMediaUrl(`${API_PREFIX_PATH}/media/photos/${photoId}?size=${size}`),
};

