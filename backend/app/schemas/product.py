"""Product schemas — the shared read/write shape of a listing draft.

Step 4 introduces these so the AI endpoints can hand a finished draft back to the caller
without inventing a second DTO; Step 5's review queue and Step 6's publisher reuse them.

``ProductRead`` mirrors every ``products`` column (the UI needs one row to render the whole
review card), while ``ProductUpdate`` is the human-edit surface: every field optional, so a
``PATCH`` only touches what the caller sent.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.db.enums import (
    AiGenerationStatus,
    AiTrigger,
    ProductStatus,
    StatusActor,
    VintedVatTreatment,
)
from app.schemas.common import BinStr, UtcDatetime
from app.schemas.photo import PhotoRead
from app.services.vision.base import ResolvedFacts

#: eBay caps a listing title at 80 characters — reject longer drafts at the door.
TITLE_MAX_CHARS = 80

#: Largest selection a single batch action may name (the UI selects page-scoped, so far less).
MAX_BATCH_ACTION = 500

#: Historical name for the bins endpoint's cap — the same 500-item selection limit.
MAX_BIN_ASSIGN_BATCH = MAX_BATCH_ACTION

#: Reusable constrained strings (kept as aliases so the field list stays readable).
TitleStr = Annotated[str, StringConstraints(strip_whitespace=True, max_length=TITLE_MAX_CHARS)]
ShortStr = Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]
IdStr = Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)]
#: A category id the chip-swap endpoint requires (non-empty after trimming).
CategoryIdStr = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)
]
ConditionStr = Annotated[str, StringConstraints(strip_whitespace=True, max_length=64)]
#: A postage preset name (``small_parcel``). Lower-cased so a capitalised form still matches
#: the ``app_settings['ebay.postage_presets']`` keys instead of reading as "unknown preset".
PresetStr = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=64)
]
#: An eBay fulfillment policy id (``6000000001`` — always numeric, but stored as text).
PolicyIdStr = Annotated[str, StringConstraints(strip_whitespace=True, max_length=64)]
CurrencyStr = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=3, max_length=3)
]


class CategoryCandidateRead(BaseModel):
    """One runner-up suggestion from the last AI grounding pass (a chip in the review UI)."""

    category_id: str
    category_name: str = ""
    category_path: str = ""
    relevancy: float | None = None
    #: ``False`` for a parent category: shown disabled, never auto-picked.
    selectable: bool = True
    source: str = "ebay_suggestions"


class ProductRead(BaseModel):
    """A product draft exactly as stored (denormalised from the newest generation)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    sku_id: int
    sku_code: str
    status: ProductStatus

    # --- Listing copy ----------------------------------------------------
    title: str | None = None
    description: str | None = None
    brand: str | None = None
    product_code: str | None = None

    # --- eBay taxonomy ---------------------------------------------------
    category_id: str | None = None
    category_name: str | None = None
    category_path: str | None = None
    #: Who chose the category: ``"manual"`` or ``"ai"`` (``NULL`` on pre-0010 rows).
    category_source: str | None = None
    #: The 3–5 eBay suggestions behind the current category (runner-up chips).
    category_candidates: list[CategoryCandidateRead] = Field(default_factory=list)
    item_specifics: dict[str, Any] = Field(default_factory=dict)

    @field_validator("category_candidates", mode="before")
    @classmethod
    def _null_candidates_to_list(cls, value: Any) -> Any:
        """A ``NULL`` JSON column is "no suggestions yet", not a validation error."""
        return value if value is not None else []

    # --- Condition / pricing ---------------------------------------------
    condition_code: str | None = None
    condition_description: str | None = None
    price_cents: int | None = None
    #: COGS and the owner's postage estimate (local money eBay never sees). ``None`` is
    #: "not known yet" — the margin report says so rather than reading it as £0.00.
    cost_cents: int | None = None
    postage_cost_cents: int | None = None
    #: Promoted Listings ad rate override (``None`` = account default, ``0`` = opt out).
    ad_rate_pct: float | None = None
    #: VAT treatment printed on a Vinted invoice for this product (``None`` = inherit the
    #: zero-rated catalog list, then standard). Local only, never sent to eBay.
    vat_treatment: VintedVatTreatment | None = None
    currency: str = "GBP"
    quantity: int = 1

    # --- Physical storage / eBay identifiers -----------------------------
    storage_bin: str | None = None
    #: Which parcel class this item ships under, and the raw policy id when one was pinned.
    postage_preset: str | None = None
    fulfillment_policy_id: str | None = None
    ebay_offer_id: str | None = None
    ebay_listing_id: str | None = None
    ebay_marketplace_id: str | None = None

    # --- Lifecycle -------------------------------------------------------
    published_at: UtcDatetime | None = None
    sold_at: UtcDatetime | None = None
    ended_at: UtcDatetime | None = None
    last_ebay_sync_at: UtcDatetime | None = None
    ai_generated_at: UtcDatetime | None = None
    archived_at: UtcDatetime | None = None

    notes: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime


class ProductCategoryRequest(BaseModel):
    """Body for ``POST /api/v1/products/{product_id}/category`` (chip swap / manual set).

    ``category_name`` / ``category_path`` are optional: when omitted the backend fills them
    from the cached ``ebay_categories`` row (or leaves them ``None`` for an uncached id).
    """

    model_config = ConfigDict(extra="forbid")

    category_id: CategoryIdStr
    category_name: str | None = Field(None, description="Leaf name; defaults to the cached row")
    category_path: str | None = Field(
        None, description="Full breadcrumb; defaults to the cached path"
    )


class ProductCategoryResponse(BaseModel):
    """Result of a chip swap: the refreshed product plus any non-fatal warnings."""

    product: ProductRead
    warnings: list[str] = Field(default_factory=list)


class ProductUpdate(BaseModel):
    """The fields a human may edit on a draft (``PATCH /products/{id}`` in Step 5)."""

    model_config = ConfigDict(extra="forbid")

    title: TitleStr | None = None
    description: str | None = None
    brand: ShortStr | None = None
    product_code: ShortStr | None = None

    category_id: IdStr | None = None
    category_name: str | None = None
    category_path: str | None = None
    item_specifics: dict[str, str] | None = None

    condition_code: ConditionStr | None = None
    condition_description: str | None = None
    price_cents: Annotated[int, Field(ge=0)] | None = None
    #: Local money, never sent to eBay (P5). ``null`` clears it back to "unknown"; a draft's
    #: COGS is optional data, so it is stored exactly as typed and never padded to zero.
    cost_cents: Annotated[int, Field(ge=0, le=100_000_000)] | None = None
    postage_cost_cents: Annotated[int, Field(ge=0, le=100_000_000)] | None = None
    #: Promoted Listings Standard ad rate override (percent). ``null`` inherits the account
    #: default, ``0`` opts the item out, ``2.0..100.0`` (one decimal) promotes at that rate.
    #: Saved locally (0 eBay calls); a live listing's ad changes only via Apply/Remove.
    ad_rate_pct: float | None = None
    #: VAT treatment for the Vinted invoice (``STANDARD`` / ``ZERO``, ``null`` = inherit).
    #: Local only (0 eBay calls) and editable in *any* status — the invoice reads it at
    #: issue time, and an already-issued document keeps its snapshot.
    vat_treatment: VintedVatTreatment | None = None
    currency: CurrencyStr | None = None
    #: Stock the listing advertises (eBay ``quantity``). ``ge=1``: ``0`` is a sold-out/sync
    #: outcome written by Inventory, never something the editor hands in.
    #: Editable on DRAFT / APPROVED / PUBLISH_FAILED only (409 PRODUCT_QUANTITY_LOCKED after).
    quantity: Annotated[int, Field(ge=1)] | None = None

    storage_bin: BinStr | None = None
    #: Postage overrides: a parcel class, or a raw policy id. Sending ``null`` clears the
    #: override so the item inherits the account default again.
    postage_preset: PresetStr | None = None
    fulfillment_policy_id: PolicyIdStr | None = None
    #: "Notes for AI": facts the camera cannot show (measurements, colourway, material,
    #: flaws, product code). Fed to the generator as fact, never published verbatim.
    #: Editable on DRAFT / APPROVED / PUBLISH_FAILED only (409 PRODUCT_NOTES_LOCKED after).
    notes: str | None = None

    def changes(self) -> dict[str, Any]:
        """Only the fields the caller actually sent (``exclude_unset`` semantics)."""
        return self.model_dump(exclude_unset=True)


# --------------------------------------------------------------------------- #
# Review queue (Step 5)
# --------------------------------------------------------------------------- #
class ProductListItem(BaseModel):
    """One row of the review queue / product table.

    Deliberately smaller than :class:`ProductRead`: the queue renders dozens of rows and
    only needs the fields an operator scans (title, price, bin, AI state) plus enough photo
    metadata to show a thumbnail.
    """

    id: int
    sku_id: int
    sku_code: str
    status: ProductStatus

    title: str | None = None
    brand: str | None = None
    product_code: str | None = None
    category_id: str | None = None
    category_name: str | None = None
    condition_code: str | None = None
    price_cents: int | None = None
    currency: str = "GBP"
    storage_bin: str | None = None

    photo_count: int = 0
    active_photo_count: int = 0
    primary_photo_id: int | None = None
    #: Cache key of the primary photo's thumbnail (``{revision}-{sha256[:12]}``). Photo ids
    #: are recycled after a draft is deleted, so the id alone cannot key the browser cache.
    primary_photo_version: str | None = None

    ai_generated_at: UtcDatetime | None = None
    #: ``True`` when the seller left "Notes for AI" on the draft (the sidebar shows a pill;
    #: the full text is only on ``ProductRead``/``ProductDetail``).
    has_notes: bool = False
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @classmethod
    def from_product(
        cls,
        product: Any,
        *,
        photo_count: int = 0,
        active_photo_count: int = 0,
        primary_photo_id: int | None = None,
        primary_photo_version: str | None = None,
    ) -> ProductListItem:
        """Build the row from the ORM product plus its aggregated photo counters."""
        return cls(
            id=product.id,
            sku_id=product.sku_id,
            sku_code=product.sku_code,
            status=product.status,
            title=product.title,
            brand=product.brand,
            product_code=product.product_code,
            category_id=product.category_id,
            category_name=product.category_name,
            condition_code=product.condition_code,
            price_cents=product.price_cents,
            currency=product.currency,
            storage_bin=product.storage_bin,
            photo_count=photo_count,
            active_photo_count=active_photo_count,
            primary_photo_id=primary_photo_id,
            primary_photo_version=primary_photo_version,
            ai_generated_at=product.ai_generated_at,
            has_notes=bool(str(product.notes or "").strip()),
            created_at=product.created_at,
            updated_at=product.updated_at,
        )


class ProductPage(BaseModel):
    """Paged product list (``GET /api/v1/products``)."""

    items: list[ProductListItem]
    total: int
    page: int
    page_size: int


class MissingAiIdsResponse(BaseModel):
    """Every ``DRAFT`` product without AI copy (``GET /api/v1/products/missing-ai/ids``).

    ``product_ids`` is the bulk-generate selection, oldest first and across all pages;
    ``sku_by_id`` lets the batch result panel label each row without another round trip.
    ``total`` is ``len(product_ids)``.
    """

    product_ids: list[int] = Field(default_factory=list)
    total: int = 0
    sku_by_id: dict[int, str] = Field(default_factory=dict)


class BinAssignRequest(BaseModel):
    """Body for ``POST /api/v1/products/bins/assign`` — bulk put-away/relocation.

    ``storage_bin`` is required (send ``null`` to clear): an omitted key must not silently
    clear every selected shelf label. Duplicate ids are de-duplicated by the service.
    """

    model_config = ConfigDict(extra="forbid")

    product_ids: list[int] = Field(min_length=1, max_length=MAX_BIN_ASSIGN_BATCH)
    storage_bin: BinStr


class BinAssignResponse(BaseModel):
    """What the bulk put-away changed: the canonical bin plus the ids on either side."""

    storage_bin: str | None = None
    updated_ids: list[int] = Field(default_factory=list)
    unchanged_ids: list[int] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Batch review actions (review page multi-select)
# --------------------------------------------------------------------------- #
class PostagePresetAssignRequest(BaseModel):
    """Body for ``POST /api/v1/products/postage-preset/assign`` — batch parcel class.

    ``postage_preset`` is required (send ``null`` to clear back to the account default) so an
    omitted key can never silently wipe every selected item's postage choice.
    """

    model_config = ConfigDict(extra="forbid")

    product_ids: list[int] = Field(min_length=1, max_length=MAX_BATCH_ACTION)
    postage_preset: PresetStr | None


class AdRateAssignRequest(BaseModel):
    """Body for ``POST /api/v1/products/ad-rate/assign`` — batch Promoted Listings ad rate.

    ``ad_rate_pct`` is required (send ``null`` to clear back to the account default) so an
    omitted key can never silently wipe every selected item's override.
    """

    model_config = ConfigDict(extra="forbid")

    product_ids: list[int] = Field(min_length=1, max_length=MAX_BATCH_ACTION)
    ad_rate_pct: float | None


class BatchApproveRequest(BaseModel):
    """Body for ``POST /api/v1/products/approve-batch`` — approve many drafts at once."""

    model_config = ConfigDict(extra="forbid")

    product_ids: list[int] = Field(min_length=1, max_length=MAX_BATCH_ACTION)


#: One product's outcome inside a batch request.
BatchOutcomeStatus = Literal["SUCCEEDED", "SKIPPED", "FAILED"]


class BatchItemResult(BaseModel):
    """What one batch action did to one product — never left implicit."""

    product_id: int
    sku_code: str | None = None
    outcome: BatchOutcomeStatus
    code: str | None = None
    message: str | None = None
    #: Approval validation messages keyed by the product field they belong to.
    fields: dict[str, str] | None = None


class BatchActionResponse(BaseModel):
    """The per-SKU ledger of one batch request: one refused item never fails the batch."""

    action: str
    total: int
    succeeded: int
    skipped: int
    failed: int
    results: list[BatchItemResult] = Field(default_factory=list)


class AiGenerationSummary(BaseModel):
    """The newest ``ai_generations`` row for a product, as the editor shows it."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    status: AiGenerationStatus
    triggered_by: AiTrigger
    provider: str
    model: str
    prompt_version: str | None = None
    latency_ms: int | None = None
    #: Verified facts the draft was written from (prompt v5) — ``None`` when nothing matched.
    resolved_facts: ResolvedFacts | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: UtcDatetime


class ProductDetail(ProductRead):
    """A full draft: every column plus ordered photos and the latest generation."""

    photos: list[PhotoRead] = Field(default_factory=list)
    excluded_photos: list[PhotoRead] = Field(default_factory=list)
    latest_generation: AiGenerationSummary | None = None
    photo_count: int = 0
    active_photo_count: int = 0


class PhotoOrderUpdate(BaseModel):
    """Body for ``PUT /api/v1/products/{id}/photos/order``.

    A ``PUT`` replaces the whole order, so the list must name every active photo exactly
    once; anything else is rejected instead of silently re-numbering a subset.
    """

    model_config = ConfigDict(extra="forbid")

    photo_ids: list[int] = Field(default_factory=list)


class ProductPhotosResponse(BaseModel):
    """The photo set of one product after a reorder/exclude/restore."""

    product_id: int
    photos: list[PhotoRead] = Field(default_factory=list)
    excluded_photos: list[PhotoRead] = Field(default_factory=list)


class PhotoRotateRequest(BaseModel):
    """Body for ``POST /api/v1/products/{id}/photos/{photo_id}/rotate``.

    Degrees are **clockwise**: ``90`` turns the photo a quarter turn to the right, ``-90``
    to the left, ``180`` upside down.
    """

    model_config = ConfigDict(extra="forbid")

    degrees: Literal[90, 180, 270, -90]


class PhotoCropRequest(BaseModel):
    """Body for ``POST /api/v1/products/{id}/photos/{photo_id}/crop``.

    The box is in pixels of the *current* processed image (after any rotation), with the
    origin at the top-left. It is clamped to the image; a box that misses entirely is
    rejected with ``422 INVALID_CROP_BOX``.
    """

    model_config = ConfigDict(extra="forbid")

    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(ge=1)
    height: int = Field(ge=1)


class PhotoMutationResponse(ProductPhotosResponse):
    """``ProductPhotosResponse`` plus what just changed (and any promoted primary)."""

    photo: PhotoRead
    promoted_photo_id: int | None = Field(
        None, description="Photo made primary because the previous primary was excluded"
    )
    unapproved: bool = Field(
        False,
        description="True when removing the last photo sent an APPROVED product back to DRAFT",
    )


class PhotoDeleteResponse(ProductPhotosResponse):
    """The refreshed photo set after a delete, plus the status fallout."""

    deleted_photo_id: int
    unapproved: bool = Field(
        False,
        description="True when removing the last photo sent an APPROVED product back to DRAFT",
    )


class ProductDeleteResponse(BaseModel):
    """What deleting a draft removed, and the label it set free."""

    product_id: int = Field(description="The product row that no longer exists")
    sku_code: str = Field(description="The SKU label the draft was holding")
    sku_freed: bool = Field(
        description="True when the SKU is back to GENERATED and can be scanned again"
    )
    deleted_photos: int = Field(description="Photo rows removed, label shot included")
    photos_cleaned: int = Field(
        description=(
            "Photos whose archive copy, thumbnail and vision copy were unlinked from disk "
            "(best effort, after the commit)"
        )
    )
    vinted_listings_deleted: int = Field(
        default=0,
        description="Purely local Vinted drafts deleted with the product (never pushed anywhere)",
    )


class StatusHistoryRead(BaseModel):
    """One ``product_status_history`` row."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    from_status: ProductStatus | None = None
    to_status: ProductStatus
    reason: str | None = None
    actor: StatusActor
    created_at: UtcDatetime


class ProductActionResponse(BaseModel):
    """Result of approve / unapprove / archive: the product and the history row it wrote."""

    product: ProductRead
    history: StatusHistoryRead


class ReviewQueueCounts(BaseModel):
    """Badge counts for the queue sidebar (global, not per page)."""

    draft_count: int = 0
    draft_missing_ai_count: int = 0
    approved_count: int = 0


class ReviewQueueResponse(BaseModel):
    """``GET /api/v1/review-queue``: FIFO drafts plus the summary counts."""

    items: list[ProductListItem]
    total: int
    page: int
    page_size: int
    counts: ReviewQueueCounts
