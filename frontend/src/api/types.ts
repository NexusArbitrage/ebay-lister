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
