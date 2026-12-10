"""Approval rules — the single gate between a ``DRAFT`` and an ``APPROVED`` listing.

PLAN.md §4.4 defines the contract, and two details are load-bearing:

* **`storage_bin` and `product_code` never block approval** (plan decision A3). They stay
  editable before *and* after publishing, so a half-finished shelf label must not stop an
  item going live. They are still patchable in any status.
* **Every failure is a field map, not a sentence.** ``422`` carries
  ``details.fields = {"price_cents": "Set a price before approving."}`` so the review form
  can highlight exactly the inputs that need attention instead of showing one generic blob.

The category check is deliberately soft: it verifies ``category_id`` against
``ebay_categories`` *only when that cache has rows for the configured marketplace*. Before
Step 6's taxonomy sync the table is empty, and Step 5 has to work standalone — so a non-empty
id is accepted then and re-verified (against a real tree) once the cache exists. When the cache
*does* know the id, it must be a **leaf**: eBay creates an offer for a parent category but
refuses to *publish* it, and that failure lands on the last stage after the offer exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import ConflictError, ValidationAppError
from app.db.base import utcnow
from app.db.enums import PhotoStatus, ProductStatus, StatusActor
from app.models.ebay import EbayCategory
from app.models.product import Product, ProductStatusHistory
from app.schemas.product import TITLE_MAX_CHARS
from app.services import listing_service

#: The single error code the review UI keys on to render inline field errors.
APPROVAL_ERROR_CODE: Final = "APPROVAL_VALIDATION_FAILED"

#: Photo states that count as "the listing has an image".
LISTING_PHOTO_STATUSES: Final = (PhotoStatus.INGESTED, PhotoStatus.UPLOADED)

#: Messages are shown verbatim under each field, so they are short and actionable.
MSG_TITLE_MISSING: Final = "A title is required."
MSG_TITLE_TOO_LONG: Final = f"Keep the title to {TITLE_MAX_CHARS} characters or fewer."
MSG_PRICE_MISSING: Final = "Set a price before approving."
MSG_PRICE_NOT_POSITIVE: Final = "The price must be greater than zero."
MSG_CONDITION_MISSING: Final = "Choose a condition."
MSG_CATEGORY_MISSING: Final = "Choose an eBay category."
MSG_CATEGORY_UNKNOWN: Final = "That category id is not in the cached eBay category tree."
MSG_CATEGORY_NOT_LEAF: Final = (
    "That category has sub-categories; choose the most specific (leaf) category."
)
MSG_PHOTOS_MISSING: Final = "Keep at least one photo in the listing."


@dataclass(frozen=True, slots=True)
class ApprovalOutcome:
    """The product after a transition plus the audit row it wrote."""

    product: Product
    history: ProductStatusHistory


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_for_approval(
    db: Session, product: Product, *, marketplace_id: str | None = None
) -> dict[str, str]:
    """Return ``{field: message}`` for everything blocking approval (empty means ready).

    Every rule runs even when an earlier one failed, so the operator sees the whole list in
    one pass instead of fixing fields one round trip at a time.
    """
    errors: dict[str, str] = {}

    title = (product.title or "").strip()
    if not title:
        errors["title"] = MSG_TITLE_MISSING
    elif len(title) > TITLE_MAX_CHARS:
        errors["title"] = MSG_TITLE_TOO_LONG

    if product.price_cents is None:
        errors["price_cents"] = MSG_PRICE_MISSING
    elif product.price_cents <= 0:
        errors["price_cents"] = MSG_PRICE_NOT_POSITIVE

    if not (product.condition_code or "").strip():
        errors["condition_code"] = MSG_CONDITION_MISSING

    category_error = check_category(db, product, marketplace_id=marketplace_id)
    if category_error is not None:
        errors["category_id"] = category_error

    if listing_photo_count(db, product) < 1:
        errors["photos"] = MSG_PHOTOS_MISSING

    return errors


def check_category(
    db: Session, product: Product, *, marketplace_id: str | None = None
) -> str | None:
    """``None`` when the category is acceptable, else the message to show."""
    category_id = (product.category_id or "").strip()
    if not category_id:
        return MSG_CATEGORY_MISSING

    marketplace = marketplace_id or get_settings().ebay_marketplace_id
    cached = int(
        db.scalar(
            select(func.count())
            .select_from(EbayCategory)
            .where(EbayCategory.marketplace_id == marketplace)
        )
        or 0
    )
    if not cached:
        # Step 6 has not synced the taxonomy yet: accept any non-empty id.
        return None

    known = db.scalar(
        select(EbayCategory).where(
            EbayCategory.marketplace_id == marketplace,
            EbayCategory.category_id == category_id,
        )
    )
    if known is None:
        return f"{MSG_CATEGORY_UNKNOWN} ({category_id})"
    if not known.is_leaf:
        # eBay happily creates an offer in a parent category but refuses to publish it, so
        # catch it here — one local check instead of a failure on the very last stage.
        return f"{MSG_CATEGORY_NOT_LEAF} ({category_id})"
    return None


def listing_photo_count(db: Session, product: Product) -> int:
    """Photos that would actually be published (label shots and exclusions excluded)."""
    return len(listing_service.active_photos(db, product))


# --------------------------------------------------------------------------- #
# Transitions
# --------------------------------------------------------------------------- #
def approve_product(
    db: Session, product_id: int, *, marketplace_id: str | None = None
) -> ApprovalOutcome:
    """``DRAFT`` → ``APPROVED``, or a ``409``/``422`` explaining why not.

    The status gate raises ``409 Conflict`` because an already-approved product is a state
    conflict, not a bad payload; every field-level problem raises ``422`` so the form can
    highlight inputs.
    """
    product = listing_service.get_product(db, product_id)
    if product.status is not ProductStatus.DRAFT:
        raise _status_conflict(product, ProductStatus.DRAFT)

    errors = validate_for_approval(db, product, marketplace_id=marketplace_id)
    if errors:
        raise ValidationAppError(
            "This listing cannot be approved yet.",
            code=APPROVAL_ERROR_CODE,
            details={"fields": errors, "product_id": product.id},
        )

    history = record_status(
        db, product, ProductStatus.APPROVED, reason="Approved from the review queue"
    )
    return ApprovalOutcome(product=product, history=history)


def unapprove_product(db: Session, product_id: int) -> ApprovalOutcome:
    """``APPROVED`` → ``DRAFT``: send an approved-but-unpublished item back for edits."""
    product = listing_service.get_product(db, product_id)
    if product.status is not ProductStatus.APPROVED:
        raise _status_conflict(product, ProductStatus.APPROVED)
    history = record_status(
        db, product, ProductStatus.DRAFT, reason="Sent back to review from the queue"
    )
    return ApprovalOutcome(product=product, history=history)


def archive_product(db: Session, product_id: int) -> ApprovalOutcome:
    """Soft-delete: hide the product everywhere and stamp ``archived_at``."""
    product = listing_service.get_product(db, product_id)
    if product.status is ProductStatus.ARCHIVED:
        raise _status_conflict(product, ProductStatus.ARCHIVED)
    history = record_status(db, product, ProductStatus.ARCHIVED, reason="Archived by the user")
    product.archived_at = utcnow()
    return ApprovalOutcome(product=product, history=history)


def record_status(
    db: Session,
    product: Product,
    to_status: ProductStatus,
    *,
    reason: str | None = None,
    actor: StatusActor = StatusActor.USER,
) -> ProductStatusHistory:
    """Flip ``product.status`` and append the audit row in one place.

    Capturing ``from_status`` before the assignment is the whole point: history rows must
    describe the transition as it happened, even if the product is moved again later.
    """
    history = ProductStatusHistory(
        product_id=product.id,
        from_status=product.status,
        to_status=to_status,
        reason=reason,
        actor=actor,
    )
    product.status = to_status
    product.updated_at = utcnow()
    db.add(history)
    return history


def get_product_history(db: Session, product_id: int) -> list[ProductStatusHistory]:
    """Chronological audit trail (oldest first), so the UI can read it top-down."""
    listing_service.get_product(db, product_id)
    return list(
        db.scalars(
            select(ProductStatusHistory)
            .where(ProductStatusHistory.product_id == product_id)
            .order_by(ProductStatusHistory.created_at, ProductStatusHistory.id)
        )
    )


def _status_conflict(product: Product, expected: ProductStatus) -> ConflictError:
    return ConflictError(
        f"Product {product.id} is {product.status.value}; expected {expected.value}.",
        code="INVALID_STATUS_TRANSITION",
        details={
            "product_id": product.id,
            "status": product.status.value,
            "expected": expected.value,
        },
    )


__all__ = [
    "APPROVAL_ERROR_CODE",
    "ApprovalOutcome",
    "approve_product",
    "archive_product",
    "check_category",
    "get_product_history",
    "listing_photo_count",
    "record_status",
    "unapprove_product",
    "validate_for_approval",
]
