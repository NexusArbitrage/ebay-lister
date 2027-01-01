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

#: The only currency eBay accepts on an offer for each marketplace. A ``USD`` price on
#: ``EBAY_GB`` is a guaranteed ``400`` from ``bulk_create_offer`` ("the price currency does not
#: match the marketplace"), and Phase 1 stores one currency per product, so the marketplace wins.
MARKETPLACE_CURRENCIES: dict[str, str] = {
    "EBAY_US": "USD",
    "EBAY_MOTORS_US": "USD",
    "EBAY_CA": "CAD",
    "EBAY_GB": "GBP",
    "EBAY_IE": "EUR",
    "EBAY_AU": "AUD",
    "EBAY_DE": "EUR",
    "EBAY_AT": "EUR",
    "EBAY_CH": "CHF",
    "EBAY_FR": "EUR",
    "EBAY_IT": "EUR",
    "EBAY_ES": "EUR",
    "EBAY_NL": "EUR",
    "EBAY_HK": "HKD",
    "EBAY_SG": "SGD",
}

#: ISO 3166-1 alpha-2 country of each marketplace — used for the inventory location address.
MARKETPLACE_COUNTRIES: dict[str, str] = {
    "EBAY_US": "US",
    "EBAY_MOTORS_US": "US",
    "EBAY_CA": "CA",
    "EBAY_GB": "GB",
    "EBAY_IE": "IE",
    "EBAY_AU": "AU",
    "EBAY_DE": "DE",
    "EBAY_AT": "AT",
    "EBAY_CH": "CH",
    "EBAY_FR": "FR",
    "EBAY_IT": "IT",
    "EBAY_ES": "ES",
    "EBAY_NL": "NL",
    "EBAY_HK": "HK",
    "EBAY_SG": "SG",
}


def locale_for_body(content_language: str) -> str:
    """``en-GB`` → ``en_GB``: eBay's two spellings of the same thing.

    ``Content-Language`` wants the hyphenated BCP-47 form, but the Sell Inventory API's
    ``InventoryItem.locale`` field wants an underscore (``en_GB``). Sending the hyphenated
    value there — or omitting the field — makes every bulk inventory call fail with
    *"Valid SKU and locale information are required for all the InventoryItems in the
    request. (25733)"*, so the conversion lives next to the marketplace table.
    """
    return content_language.strip().replace("-", "_")


def currency_for_marketplace(marketplace_id: str, fallback: str = "") -> str:
    """Currency eBay accepts on an offer in ``marketplace_id``; ``fallback`` when unknown.

    ``bulk_create_offer`` rejects the entire batch when ``pricingSummary.price.currency`` is not
    the marketplace's currency, so the marketplace — not the product row — decides this value.
    """
    return MARKETPLACE_CURRENCIES.get(marketplace_id.strip().upper(), fallback.strip().upper())


def country_for_marketplace(marketplace_id: str) -> str:
    """ISO-3166 alpha-2 country of ``marketplace_id`` (``""`` when unknown)."""
    return MARKETPLACE_COUNTRIES.get(marketplace_id.strip().upper(), "")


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
    #: Unlink an inbox file once its bytes are archived *and* the scan transaction committed
    #: (also for a duplicate whose archive copy is verified on disk). Off means ``data/inbox``
    #: is only ever read and something else — Syncthing, or you — has to drain it.
    ingest_remove_consumed_inbox_files: bool = True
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
    #: Retries *after* the first attempt when the model returns unusable JSON or a transient
    #: provider failure (HTTP 429/5xx, timeout). A permanent status (400/401/403/404) is never
    #: retried. Only ``VISION_PROVIDER=gemini`` and the fake provider act on this.
    gemini_max_retries: int = 2
    #: Retries the fallback model gets. Used only when ``gemini_fallback_model`` is set and the
    #: primary spent its retries on HTTP 429/503.
    gemini_fallback_max_retries: int = 1
    #: Base delay for the exponential backoff between attempts (seconds).
    gemini_retry_backoff_seconds: float = 2.0
    #: Ceiling for a single backoff sleep, including a server ``Retry-After`` hint (seconds).
    gemini_retry_max_backoff_seconds: float = 12.0
    #: Jitter fraction applied to the exponential delay: ``0`` is deterministic, ``1`` is full
    #: jitter (uniform in ``[0, delay]``). Keeps a batch off the same retry cadence.
    gemini_retry_jitter: float = 0.5
    #: Optional second model tried when the primary is still ``503``/``429`` after its retries.
    #: Blank disables the fallback (the default — a fallback costs a different model's quota).
    gemini_fallback_model: str = ""
    gemini_temperature: float = 0.4
    gemini_prompt_version: str = "v1"
    #: Soft guard: refuse to start new calls once today's attempts reach this.
    gemini_daily_call_budget: int = 200
    gemini_validate_model_on_startup: bool = True
    # --- Printed-code identification + grounded lookup (prompt v5) -------- #
    #: Run the identify → resolve pre-pass: read the model / FCC ID printed on the photos and
    #: verify what it identifies with a grounded web search before the draft is written.
    #: Off means the pipeline behaves exactly as it did before: photos and notes only.
    gemini_model_lookup_enabled: bool = True
    #: A grounded lookup answered below this confidence is discarded (the draft then rests on
    #: the photos alone, with a warning).
    gemini_lookup_min_confidence: float = 0.6
    #: Days a *negative* lookup ("no published source names this code") is remembered. A
    #: positive lookup never expires — a product's real model number does not change.
    gemini_lookup_no_match_ttl_days: int = 30

    # --- eBay ------------------------------------------------------------
    ebay_env: str = "sandbox"
    ebay_marketplace_id: str = "EBAY_US"
    ebay_category_tree_id: str = "0"
    #: Days a cached ``getCategorySuggestions`` answer stays fresh. Per-title caching keeps
    #: re-drafts inside the 5,000 calls/day Taxonomy limit; ``0`` re-queries every time.
    ebay_category_suggestion_ttl_days: int = 30
    ebay_listing_format: str = "fixed_price"
    ebay_default_condition: str = "USED_EXCELLENT"
    ebay_default_currency: str = "GBP"
    ebay_bulk_chunk_size: int = 25
    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    ebay_refresh_token: str = ""
    #: Only used by ``scripts/ebay_oauth_bootstrap.py`` when minting a refresh token.
    ebay_redirect_uri: str = ""
    #: Offer ``merchantLocationKey``; must name an inventory location on the account. Blank is
    #: allowed (eBay treats the field as optional) — ``POST /ebay/sync/location`` creates one.
    ebay_merchant_location_key: str = ""
    ebay_merchant_location_name: str = "Default warehouse"
    #: Address used when the sync route creates the location; the country defaults to the
    #: marketplace's own country (``MARKETPLACE_COUNTRIES``) when left blank.
    ebay_merchant_location_country: str = ""
    ebay_merchant_location_city: str = ""
    ebay_merchant_location_postal_code: str = ""
    ebay_fulfillment_policy_id: str = ""
    ebay_payment_policy_id: str = ""
    ebay_return_policy_id: str = ""
    #: Retries *after* the first attempt on ``429``/``5xx`` (each retry is a metered call).
    ebay_max_retries: int = 3
    ebay_retry_backoff_seconds: float = 2.0
    ebay_request_timeout_seconds: int = 30
    #: eBay rejects a listing with more images than this; the mapper truncates.
    ebay_max_images_per_listing: int = 12
    #: Records per page when inventory sync polls eBay (100 is eBay's maximum).
    ebay_sync_page_size: int = 100
    #: Hard cap on pages per collection, so one sync can never walk an unbounded feed.
    ebay_sync_max_pages: int = 20
    #: How far back the sync looks for sold units when it counts ``quantity_sold``.
    ebay_sales_lookback_days: int = 60
    #: Whether the sync may follow up an order whose payload carried no inline ``shipments[]``
    #: with ``GET /order/{orderId}/shipping_fulfillment`` (one metered call per order) so the
    #: label's carrier, tracking number and label date are captured. ``False`` keeps the sync at
    #: the strict 0-extra-call budget (the inline ``shipments[]`` is still read).
    ebay_label_detail_enabled: bool = True
    #: Hard cap on those follow-up calls per sync. A feed that stopped sending inline shipments
    #: must never turn one sync into hundreds of metered calls.
    ebay_label_detail_max_calls: int = 10
    #: Minutes between *background* inventory syncs. ``0`` — the default — keeps the app
    #: pull-only: eBay is read when the operator presses Sync, never on a timer, so an idle app
    #: spends no metered calls. Any positive value starts :mod:`app.workers.ebay_sync`.
    ebay_background_sync_minutes: int = 0
    #: How many minutes a listing that disappeared from eBay stays flagged before the sync
    #: auto-marks it ``ENDED``. This is the fallback for the editable
    #: ``app_settings['ebay.sync_policy'].missing_grace_minutes`` value.
    ebay_sync_missing_grace_minutes: int = 60
    #: RFC 9421 digital-signature key for the UK/EU Sell Finances API (``apiz`` host). All
    #: three values are printed by ``scripts/ebay_signing_key_bootstrap.py``; ``jwe`` and
    #: ``private_key`` are what signs a request, ``key_id`` is informational (the JWE
    #: itself carries the ``kid`` eBay verifies against).
    ebay_signing_key_id: str = ""
    ebay_signing_jwe: str = ""
    ebay_signing_private_key: str = ""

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

    # --- Daily SQLite backups → private R2 bucket -------------------------- #
    #: Master switch for the *automatic* schedule. ``POST /api/v1/backups/run`` still works
    #: when this is false: the flag pauses the timer, it does not disable manual backups.
    r2_backup_enabled: bool = True
    #: Private bucket holding the gzipped snapshots. Deliberately separate from ``R2_BUCKET``,
    #: which is public so eBay can fetch listing images; backups are never served publicly.
    r2_backup_bucket: str = ""
    #: Key prefix inside the backup bucket.
    r2_backup_key_prefix: str = "db/"
    #: Hours between automatic backups (the worker ticks more often and asks "is one due?").
    r2_backup_interval_hours: int = 24
    #: Archives older than this many days are pruned after a successful upload. The newest
    #: object is never deleted, so a long outage can never leave the bucket empty.
    r2_backup_retention_days: int = 30

    # --- Xero (P2-9) — manual-only, dormant by default --------------------- #
    #: Xero app credentials (a "Web app" from developer.xero.com). Blank = dormant: no
    #: client is built for real traffic and every push is refused with a typed error.
    xero_client_id: str = ""
    xero_client_secret: str = ""
    #: Must match the redirect URI registered on the Xero app byte for byte.
    xero_redirect_uri: str = "http://127.0.0.1:8000/api/v1/xero/callback"
    #: Granular scopes (Xero Web/PKCE apps created from March 2026). Deliberately **no**
    #: ``accounting.journals.read``: nothing in this app ever calls ``GET /Journals``.
    xero_scopes: str = (
        "offline_access accounting.invoices accounting.manualjournals "
        "accounting.attachments accounting.contacts accounting.settings.read"
    )
    xero_authorize_url: str = "https://login.xero.com/identity/connect/authorize"
    xero_token_url: str = "https://identity.xero.com/connect/token"
    xero_connections_url: str = "https://api.xero.com/connections"
    xero_api_base_url: str = "https://api.xero.com/api.xro/2.0"
    #: Master gate for anything that writes to Xero. ``false`` (the default) keeps the whole
    #: integration read-only: previews and staging are local, ``POST .../xero/push`` is a 409.
    xero_push_enabled: bool = False
    #: Document status the pushed invoice/bill/manual journal is created with:
    #: ``AUTHORISED`` (default: straight into the ledger) or ``DRAFT`` (review in Xero first).
    xero_push_status: str = "AUTHORISED"
    #: Seconds per HTTP phase for Xero calls.
    xero_request_timeout_seconds: int = 30

    # --- Vinted via Dotb Public REST API v1 (P2-12) — the mirror plus local drafts --- #
    #: Dotb API token (dashboard → Settings → API tokens). Blank = dormant: the Vinted
    #: section reports itself unconfigured and no Dotb call is ever made.
    dotb_api_token: str = ""
    dotb_api_base_url: str = "https://dotb.io/api/public/v1"
    #: Standard Webhooks signing secret (``whsec_…``) for ``POST /vinted/webhooks/dotb``.
    #: Blank keeps the receiver dormant (every delivery is refused before it is read).
    dotb_webhook_secret: str = ""
    #: Scopes granted to the token, informational (shown on the Vinted page). Stage 2A adds
    #: ``items_write`` — the one write scope the pending-item drafts (``POST``/``PATCH``/
    #: ``DELETE /items`` and ``POST /items/{id}/photos``) need. The token should carry all
    #: four; the read scopes alone still cover the mirror.
    dotb_api_scopes: str = "accounts_read orders_read items_read items_write"
    #: Master gates for anything that writes through Dotb. Both stay ``false`` by default:
    #: ``VINTED_WRITE_ENABLED`` opens the **Dotb pending-item** writes (create/update/delete
    #: an item, upload a photo, and the taxonomy reads that feed the editor) — none of it
    #: touches Vinted, so it needs no connected extension. ``VINTED_DIRECT_PUBLISH_ENABLED``
    #: opens everything that acts on Vinted itself (scheduling, including a Vinted draft with
    #: ``publish: false``) and is still refused for the writes Stage 2B has not shipped.
    vinted_write_enabled: bool = False
    vinted_direct_publish_enabled: bool = False
    #: Seconds per HTTP phase for Dotb calls.
    vinted_request_timeout_seconds: int = 30
    #: Seconds for one multipart photo upload (``POST /items/{id}/photos``): an ~8 MB body
    #: over a home uplink needs more than the JSON timeout.
    vinted_upload_timeout_seconds: int = 120
    #: How far back a sync walks ``/orders`` (the window's start is this plus the overlap).
    vinted_sync_lookback_days: int = 60
    #: Extra days re-read before ``window_start`` so a late status change near the boundary
    #: is never missed (the sync re-reads and the upsert is idempotent).
    vinted_sync_overlap_days: int = 2
    #: Days a delivered order stays ``DELIVERED_HOLD`` before it clears to
    #: ``CLEARED_AVAILABLE`` (Vinted's payout window).
    vinted_clear_hold_days: int = 14
    #: Cap on per-order ``GET /orders/{id}`` refreshes in one sync (flow events, changed
    #: statuses). Keeps a 60-day backfill inside the 60 requests/minute token budget.
    vinted_max_order_refreshes: int = 50
    #: Minutes between *background* Vinted syncs. ``0`` — the default — keeps the app
    #: pull-only: Dotb is read when the operator presses Sync, never on a timer.
    vinted_background_sync_minutes: int = 0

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
    def ebay_finances_api_base_url(self) -> str:
        """Root URL of the Sell Finances API — a **different host** from the Sell APIs.

        eBay serves the Finances API from ``apiz`` (not ``api``) in both environments: calling
        ``/sell/finances/v1/payout`` on ``api.ebay.com`` answers 404, so every finance request
        goes through :meth:`EbayClient.get_json` with this base.
        """
        host = "apiz.ebay.com" if self.ebay_env == "production" else "apiz.sandbox.ebay.com"
        return f"https://{host}"

    @property
    def ebay_oauth_token_url(self) -> str:
        """Refresh-token exchange endpoint (identical path in both environments)."""
        return f"{self.ebay_api_base_url}/identity/v1/oauth2/token"

    @property
    def ebay_key_management_api_base_url(self) -> str:
        """Root URL of the Key Management API — the same ``apiz`` host as Sell Finances."""
        host = "apiz.ebay.com" if self.ebay_env == "production" else "apiz.sandbox.ebay.com"
        return f"https://{host}"

    @property
    def ebay_signing_configured(self) -> bool:
        """``True`` when both halves of the RFC 9421 signing key (JWE + private key) are set."""
        return bool(self.ebay_signing_jwe.strip() and self.ebay_signing_private_key.strip())

    @property
    def ebay_content_language(self) -> str:
        """``Content-Language`` header value matching ``EBAY_MARKETPLACE_ID``."""
        return MARKETPLACE_CONTENT_LANGUAGES.get(
            self.ebay_marketplace_id.strip().upper(), DEFAULT_CONTENT_LANGUAGE
        )

    @property
    def ebay_item_locale(self) -> str:
        """``InventoryItem.locale`` for ``EBAY_MARKETPLACE_ID`` — ``en_GB``, not ``en-GB``.

        ``bulkCreateOrReplaceInventoryItem`` rejects the whole batch when an item carries no
        locale ("Valid SKU and locale information are required ... (25733)"), and the body
        wants an underscore while the ``Content-Language`` header keeps the hyphen.
        """
        return locale_for_body(self.ebay_content_language)

    @property
    def ebay_marketplace_currency(self) -> str:
        """Currency eBay accepts on an offer for ``EBAY_MARKETPLACE_ID`` (``GBP`` for GB).

        Empty for a marketplace absent from :data:`MARKETPLACE_CURRENCIES`, so the mapper can
        fall back to the product's own currency instead of guessing.
        """
        return currency_for_marketplace(self.ebay_marketplace_id)

    @property
    def ebay_marketplace_country(self) -> str:
        """ISO-3166 alpha-2 country of the marketplace (``GB`` for ``EBAY_GB``)."""
        return country_for_marketplace(self.ebay_marketplace_id)

    @property
    def ebay_location_country(self) -> str:
        """Country for the inventory location address: configured, else the marketplace's."""
        return self.ebay_merchant_location_country.strip().upper() or self.ebay_marketplace_country

    @property
    def ebay_configured(self) -> bool:
        return all(
            value.strip()
            for value in (self.ebay_client_id, self.ebay_client_secret, self.ebay_refresh_token)
        )

    @property
    def ebay_background_sync_enabled(self) -> bool:
        """``True`` when polling is switched on *and* there are credentials to poll with.

        Both halves are needed: a positive interval with blank credentials would only make one
        failing thread wake up every N minutes, which is worse than not polling at all.
        """
        return int(self.ebay_background_sync_minutes) > 0 and self.ebay_configured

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

    @property
    def r2_backup_configured(self) -> bool:
        """``True`` when there is a backup bucket plus the credentials to write it with.

        The account id and API token are the same ones the image host uses; only the bucket is
        separate. ``R2_PUBLIC_BASE_URL`` is **not** required: the backup bucket is private and
        nothing ever links to an archive over HTTP.
        """
        return all(
            value.strip()
            for value in (
                self.r2_account_id,
                self.r2_backup_bucket,
                self.r2_access_key_id,
                self.r2_secret_access_key,
            )
        )

    @property
    def r2_backup_endpoint(self) -> str:
        """S3 endpoint for the backup bucket (the same R2 account as the image host)."""
        return self.r2_endpoint

    @property
    def r2_backup_prefix(self) -> str:
        """``R2_BACKUP_KEY_PREFIX`` with a guaranteed trailing slash."""
        prefix = self.r2_backup_key_prefix.strip().strip("/")
        return f"{prefix}/" if prefix else ""

    @property
    def xero_configured(self) -> bool:
        """``True`` when the Xero app credentials are present (client id + secret)."""
        return bool(self.xero_client_id.strip() and self.xero_client_secret.strip())

    @property
    def xero_scope_list(self) -> list[str]:
        """``XERO_SCOPES`` split into the list the authorize/token endpoints expect."""
        return [scope for scope in self.xero_scopes.replace(",", " ").split() if scope]

    @property
    def xero_push_ready(self) -> bool:
        """``True`` when credentials are set *and* the master push gate is open."""
        return self.xero_configured and bool(self.xero_push_enabled)

    @field_validator("xero_push_status")
    @classmethod
    def _normalise_xero_push_status(cls, value: str) -> str:
        normalised = value.strip().upper()
        return normalised if normalised in ("AUTHORISED", "DRAFT") else "AUTHORISED"

    @property
    def dotb_configured(self) -> bool:
        """``True`` when a Dotb API token is present."""
        return bool(self.dotb_api_token.strip())

    @property
    def dotb_webhook_configured(self) -> bool:
        """``True`` when the Standard Webhooks signing secret is present."""
        return bool(self.dotb_webhook_secret.strip())

    @property
    def dotb_base_url(self) -> str:
        """``DOTB_API_BASE_URL`` without a trailing slash (paths are appended)."""
        return self.dotb_api_base_url.strip().rstrip("/")

    @property
    def vinted_scope_list(self) -> list[str]:
        """``DOTB_API_SCOPES`` split into the list the Vinted page renders."""
        return [scope for scope in self.dotb_api_scopes.replace(",", " ").split() if scope]

    @property
    def vinted_background_sync_enabled(self) -> bool:
        """``True`` when polling is switched on *and* there is a Dotb token to poll with."""
        return int(self.vinted_background_sync_minutes) > 0 and self.dotb_configured


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings instance (call ``get_settings.cache_clear()`` in tests)."""
    return Settings()
