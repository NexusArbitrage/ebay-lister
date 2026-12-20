"""Response schemas for the system endpoints (health / config / stats)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class DatabaseHealth(BaseModel):
    ok: bool
    dialect: str
    error: str | None = None


class DataDirsHealth(BaseModel):
    ok: bool
    missing: list[str] = Field(default_factory=list)


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    service: str
    version: str
    environment: str
    timestamp: datetime
    database: DatabaseHealth
    data_dirs: DataDirsHealth


class SkuDefaults(BaseModel):
    prefix: str
    padding: int
    separator: str


class ConfigFeatures(BaseModel):
    """Which optional integrations are configured.

    Step 1 only *reports* these; no client is constructed and no network call is made.
    """

    gemini_configured: bool
    ebay_configured: bool
    r2_configured: bool
    watcher_enabled: bool
    #: Xero app credentials present (the link stays dormant until connected **and** pushed).
    xero_configured: bool = False


class ConfigPaths(BaseModel):
    inbox: str
    processed: str
    derived_ai: str
    labels: str


class AppConfigResponse(BaseModel):
    app_env: str
    version: str
    marketplace_id: str
    category_tree_id: str
    currency: str
    listing_format: str
    default_condition: str
    bulk_chunk_size: int
    vision_provider: str
    vision_model: str
    label_layout: str
    sku_defaults: SkuDefaults
    features: ConfigFeatures
    paths: ConfigPaths
    cors_origins: list[str]


class StatsResponse(BaseModel):
    total_products: int
    total_skus: int
    total_photos: int
    products_by_status: dict[str, int]
    pending_review: int
    approved_not_published: int
    #: Photos with ``product_id IS NULL`` — arrivals that missed their QR label (Step 3).
    orphan_photos: int = 0
