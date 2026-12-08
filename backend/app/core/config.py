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

#: ``Content-Language`` eBay expects for each marketplace (Sell APIs reject a mismatch).
MARKETPLACE_CONTENT_LANGUAGES: dict[str, str] = {
    "EBAY_US": "en-US",
    "EBAY_CA": "en-CA",
    "EBAY_GB": "en-GB",
    "EBAY_IE": "en-IE",
    "EBAY_AU": "en-AU",
    "EBAY_DE": "de-DE",
    "EBAY_AT": "de-AT",
    "EBAY_CH": "de-CH",
    "EBAY_FR": "fr-FR",
    "EBAY_IT": "it-IT",
    "EBAY_ES": "es-ES",
    "EBAY_NL": "nl-NL",
    "EBAY_HK": "zh-HK",
    "EBAY_SG": "en-SG",
    "EBAY_MOTORS_US": "en-US",
}

#: Default language when the marketplace is not in the table above.
DEFAULT_CONTENT_LANGUAGE = "en-US"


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

    # --- Ingestion / watcher (Step 3) -------------------------------------
    watcher_enabled: bool = True
    photo_extensions: str = ".jpg,.jpeg,.png,.webp"
    #: Seconds of quiet before a burst of synced files triggers one batch scan.
    watcher_debounce_seconds: float = 3.0
    #: Longest edge of the normalised copy written to ``data/processed``.
    photo_max_dimension: int = 2000
    #: Longest edge of the grid thumbnail written to ``data/derived/thumbs``.
    thumbnail_max_dimension: int = 400
    #: Longest edge of the vision-ready copy written to ``data/derived/ai``.
    ai_image_max_dimension: int = 1024
    #: JPEG quality for every derived image.
    photo_jpeg_quality: int = 90
    #: UTC offset applied when neither EXIF nor the filename carries a timezone.
    exif_timezone_offset: str = "-05:00"
    #: Run the OpenCV QR fallback (CLAHE / adaptive threshold / upscale) when zxing
    #: finds nothing on the raw photo.
    qr_preprocess: bool = True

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
    gemini_api_base_url: str = "https://generativelanguage.googleapis.com"
    gemini_max_images: int = 8
    #: Seconds a single Gemini request may take before it is abandoned.
    gemini_timeout_seconds: int = 90
    #: Retries *after* the first attempt when the model returns unusable JSON.
    gemini_max_retries: int = 2
    gemini_temperature: float = 0.4
    gemini_prompt_version: str = "v1"
    #: Soft guard: refuse to start new calls once today's attempts reach this.
    gemini_daily_call_budget: int = 200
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
    #: Only used by ``scripts/ebay_oauth_bootstrap.py`` when minting a refresh token.
    ebay_redirect_uri: str = ""
    ebay_merchant_location_key: str = ""
    ebay_fulfillment_policy_id: str = ""
    ebay_payment_policy_id: str = ""
    ebay_return_policy_id: str = ""
    #: Retries *after* the first attempt on ``429``/``5xx`` (each retry is a metered call).
    ebay_max_retries: int = 3
    ebay_retry_backoff_seconds: float = 2.0
    ebay_request_timeout_seconds: int = 30
    #: eBay rejects a listing with more images than this; the mapper truncates.
    ebay_max_images_per_listing: int = 12

    # --- Cloudflare R2 ---------------------------------------------------
    r2_account_id: str = ""
    r2_bucket: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_public_base_url: str = ""
    #: ``https://<account_id>.r2.cloudflarestorage.com``; derived when blank.
    r2_endpoint_url: str = ""
    r2_key_prefix: str = "ebay/"
    r2_region: str = "auto"
    r2_cache_control: str = "public, max-age=31536000, immutable"

    @field_validator("app_log_level")
    @classmethod
    def _normalise_log_level(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("ebay_env")
    @classmethod
    def _normalise_ebay_env(cls, value: str) -> str:
        normalised = value.strip().lower()
        return normalised if normalised in ("sandbox", "production") else "sandbox"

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
    def ebay_api_base_url(self) -> str:
        """Root URL of the Sell/Taxonomy APIs for the configured environment."""
        host = "api.ebay.com" if self.ebay_env == "production" else "api.sandbox.ebay.com"
        return f"https://{host}"

    @property
    def ebay_oauth_token_url(self) -> str:
        """Refresh-token exchange endpoint (identical path in both environments)."""
        return f"{self.ebay_api_base_url}/identity/v1/oauth2/token"

    @property
    def ebay_content_language(self) -> str:
        """``Content-Language`` header value matching ``EBAY_MARKETPLACE_ID``."""
        return MARKETPLACE_CONTENT_LANGUAGES.get(
            self.ebay_marketplace_id.strip().upper(), DEFAULT_CONTENT_LANGUAGE
        )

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

    @property
    def r2_endpoint(self) -> str:
        """S3 endpoint for R2: ``R2_ENDPOINT_URL`` or the account-derived default."""
        configured = self.r2_endpoint_url.strip()
        if configured:
            return configured.rstrip("/")
        return f"https://{self.r2_account_id.strip()}.r2.cloudflarestorage.com"

    @property
    def r2_prefix(self) -> str:
        """``R2_KEY_PREFIX`` with a guaranteed trailing slash."""
        prefix = self.r2_key_prefix.strip().strip("/")
        return f"{prefix}/" if prefix else ""

    @property
    def r2_public_base(self) -> str:
        """``R2_PUBLIC_BASE_URL`` without a trailing slash (keys are appended)."""
        return self.r2_public_base_url.strip().rstrip("/")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings instance (call ``get_settings.cache_clear()`` in tests)."""
    return Settings()
