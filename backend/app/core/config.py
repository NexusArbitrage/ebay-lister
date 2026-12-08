"""Typed application settings.

Every value is overridable through the environment (or a ``.env`` file). Nothing in
this module talks to the network: building :class:`Settings` is a pure, cached read.

Note that Step 1 deliberately does **not** create a Gemini client, an S3/R2 client or
an eBay HTTP session. Keys may be blank; the app must still boot cleanly.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Looked up in order; missing files are ignored. The tuple covers running uvicorn
# from ``backend/`` (``.env``), from the repository root (``backend/.env``) and from
# a sibling directory (``../.env``).
ENV_FILES = (".env", "backend/.env", "../.env")


class Settings(BaseSettings):
    """Runtime configuration for the backend."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Application -----------------------------------------------------
    app_env: str = "development"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    app_log_level: str = "INFO"
    cors_origins: str = "http://127.0.0.1:5173,http://localhost:5173"

    # --- Storage / paths -------------------------------------------------
    database_url: str = "sqlite:///./data/db/app.db"
    data_dir: Path = Path("./data")
    inbox_dir: Path | None = None
    processed_dir: Path | None = None
    derived_dir: Path | None = None
    labels_dir: Path | None = None
    log_dir: Path | None = None

    # --- Ingestion (watcher itself is wired in Step 3) --------------------
    watcher_enabled: bool = True
    photo_extensions: str = ".jpg,.jpeg,.png,.webp"

    # --- SKU / QR / labels ----------------------------------------------
    qr_decoder: str = "zxing"
    qr_boundary_rule: str = "label_first"
    sku_default_prefix: str = "SKU"
    sku_default_padding: int = 4
    sku_separator: str = "-"
    label_layout: str = "avery_5160"
    label_qr_size_mm: int = 25

    # --- Vision / LLM (client construction is Step 4) ---------------------
    vision_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_max_images: int = 8
    gemini_validate_model_on_startup: bool = True

    # --- eBay ------------------------------------------------------------
    ebay_env: str = "sandbox"
    ebay_marketplace_id: str = "EBAY_US"
    ebay_category_tree_id: str = "0"
    ebay_listing_format: str = "fixed_price"
    ebay_default_condition: str = "USED_GOOD"
    ebay_default_currency: str = "USD"
    ebay_bulk_chunk_size: int = 25
    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    ebay_refresh_token: str = ""

    # --- Cloudflare R2 ---------------------------------------------------
    r2_account_id: str = ""
    r2_bucket: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_public_base_url: str = ""

    @field_validator("app_log_level")
    @classmethod
    def _normalise_log_level(cls, value: str) -> str:
        return value.strip().upper()

    @property
    def cors_origin_list(self) -> list[str]:
        """CORS origins as a list (comma separated in the environment)."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def photo_extension_list(self) -> list[str]:
        """Lower-cased, dot-prefixed photo extensions."""
        extensions = []
        for raw in self.photo_extensions.split(","):
            ext = raw.strip().lower()
            if not ext:
                continue
            extensions.append(ext if ext.startswith(".") else f".{ext}")
        return extensions

    @property
    def gemini_configured(self) -> bool:
        return bool(self.gemini_api_key.strip())

    @property
    def ebay_configured(self) -> bool:
        return all(
            value.strip()
            for value in (self.ebay_client_id, self.ebay_client_secret, self.ebay_refresh_token)
        )

    @property
    def r2_configured(self) -> bool:
        return all(
            value.strip()
            for value in (
                self.r2_account_id,
                self.r2_bucket,
                self.r2_access_key_id,
                self.r2_secret_access_key,
                self.r2_public_base_url,
            )
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings instance (call ``get_settings.cache_clear()`` in tests)."""
    return Settings()
