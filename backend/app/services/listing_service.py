"""Draft assembly for the local review queue — Module 4 (PLAN.md §4.4).

Three responsibilities live here, and nowhere else:

* **Reading** — :func:`list_products` (filter/search/paginate), :func:`get_review_queue`
  (FIFO drafts + badge counts) and :func:`get_product_detail` (product + ordered photos +
  the newest AI attempt). The queue is the operator's worklist, so the ordering is
  deliberate: oldest draft first, because the oldest unlisted stock is the money sitting
  longest on the shelf.
* **Editing** — :func:`update_product` applies only the fields the caller sent, and
  :func:`reorder_photos` owns ``sort_index`` / ``is_primary`` so exactly one photo is ever
  primary.
* **Photo curation** — :func:`exclude_photo` / :func:`restore_photo` move a photo between
  ``INGESTED`` and ``EXCLUDED``. Excluding the primary always promotes a successor, because
  a listing with photos but no primary would make Step 6 send the wrong hero image.

Nothing here touches R2, eBay or Gemini: Step 5 is entirely local.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.core.exceptions import ConflictError, NotFoundError, ValidationAppError
from app.db.base import utcnow
from app.db.enums import PhotoStatus, ProductStatus
from app.models.ai import AiGeneration
from app.models.photo import Photo
from app.models.product import Product
from app.schemas.product import ProductUpdate
from app.services import listing_rules, settings_service

DEFAULT_PAGE_SIZE: Final = 25
MAX_PAGE_SIZE: Final = 200

#: Photo statuses that belong to the listing. ``EXCLUDED`` and the upload-failure states do
#: not, which is what makes "at least one photo" a meaningful approval rule.
ACTIVE_PHOTO_STATUSES: Final = (PhotoStatus.INGESTED, PhotoStatus.UPLOADED)

SortKey = Literal["oldest", "newest", "updated", "title", "price"]

#: Accepted ``sort`` values for ``GET /api/v1/products``.
SORT_KEYS: Final = ("oldest", "newest", "updated", "title", "price")

#: The queue's default: first in, first reviewed.
DEFAULT_SORT: Final[SortKey] = "oldest"

_SORT_ORDERS: dict[SortKey, tuple[ColumnElement[Any], ...]] = {
    "oldest": (Product.created_at.asc(), Product.id.asc()),
    "newest": (Product.created_at.desc(), Product.id.desc()),
    "updated": (Product.updated_at.desc(), Product.id.desc()),
    "title": (func.lower(func.coalesce(Product.title, "")).asc(), Product.id.asc()),
    "price": (Product.price_cents.asc(), Product.id.asc()),
}


# --------------------------------------------------------------------------- #
# Result shapes
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class ProductSummary:
    """A product row plus the photo aggregates the list view renders."""

    product: Product
    photo_count: int
    active_photo_count: int
    primary_photo_id: int | None


@dataclass(frozen=True, slots=True)
class ProductDetail:
    """Everything the review editor needs for one product."""

    product: Product
    photos: list[Photo]
    excluded_photos: list[Photo]
    latest_generation: AiGeneration | None

    @property
    def photo_count(self) -> int:
        return len(self.photos) + len(self.excluded_photos)

    @property
    def active_photo_count(self) -> int:
        return len(self.photos)


@dataclass(frozen=True, slots=True)
class QueueCounts:
    """Sidebar badge numbers (global, not limited to the current page)."""

    draft_count: int
    draft_missing_ai_count: int
    approved_count: int


@dataclass(frozen=True, slots=True)
class ReviewQueue:
    """One page of the FIFO draft queue plus its counts."""

    items: list[ProductSummary]
    total: int
    page: int
    page_size: int
    counts: QueueCounts


@dataclass(frozen=True, slots=True)
class PhotoMutation:
    """Outcome of an exclude/restore: the photo touched and any promoted primary."""

    photo: Photo
    promoted: Photo | None = None


# --------------------------------------------------------------------------- #
# Look-ups
# --------------------------------------------------------------------------- #
def get_product(db: Session, product_id: int) -> Product:
    """Load one product or fail with the project's uniform ``404``."""
    product = db.get(Product, product_id)
    if product is None:
        raise NotFoundError(
            f"Product {product_id} does not exist.", details={"product_id": product_id}
        )
    return product


def get_photo(db: Session, product: Product, photo_id: int) -> Photo:
    """Load one of ``product``'s photos (a foreign photo id is a ``404``, not a ``403``)."""
    photo = db.get(Photo, photo_id)
    if photo is None or photo.product_id != product.id:
        raise NotFoundError(
            f"Photo {photo_id} does not belong to product {product.id}.",
            details={"product_id": product.id, "photo_id": photo_id},
        )
    return photo


# --------------------------------------------------------------------------- #
# Read: lists, queue, detail
# --------------------------------------------------------------------------- #
def list_products(
    db: Session,
    *,
    status: ProductStatus | None = None,
    q: str | None = None,
    storage_bin: str | None = None,
    has_ai: bool | None = None,
    sort: str = DEFAULT_SORT,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[list[ProductSummary], int]:
    """Filtered, paginated products plus the unpaginated total.

    ``status=None`` means "everything except ``ARCHIVED``": archived stock is soft-deleted,
    so it only appears when the caller asks for it by name.
    """
    page, page_size = normalise_pagination(page, page_size)
    order = _normalise_sort(sort)

    conditions: list[ColumnElement[bool]] = []
    if status is None:
        conditions.append(Product.status != ProductStatus.ARCHIVED)
    else:
        conditions.append(Product.status == status)
    if storage_bin and storage_bin.strip():
        conditions.append(func.lower(Product.storage_bin) == storage_bin.strip().lower())
    if has_ai is True:
        conditions.append(Product.ai_generated_at.is_not(None))
    elif has_ai is False:
        conditions.append(Product.ai_generated_at.is_(None))
    search = _search_clause(q)
    if search is not None:
        conditions.append(search)

    total = _count(db, *conditions)
    rows = list(
        db.scalars(
            select(Product)
            .where(*conditions)
            .order_by(*_SORT_ORDERS[order])
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )
    return summarise(db, rows), total


def get_review_queue(
    db: Session, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE
) -> ReviewQueue:
    """``DRAFT`` products, oldest first, with the counts the sidebar badges show."""
    items, total = list_products(
        db,
        status=ProductStatus.DRAFT,
        sort="oldest",
        page=page,
        page_size=page_size,
    )
    return ReviewQueue(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        counts=queue_counts(db),
    )


def queue_counts(db: Session) -> QueueCounts:
    """How many drafts are waiting, how many lack AI copy, how many are approved."""
    return QueueCounts(
        draft_count=_count(db, Product.status == ProductStatus.DRAFT),
        draft_missing_ai_count=_count(
            db, Product.status == ProductStatus.DRAFT, Product.ai_generated_at.is_(None)
        ),
        approved_count=_count(db, Product.status == ProductStatus.APPROVED),
    )


def get_product_detail(db: Session, product_id: int) -> ProductDetail:
    """The whole review card: columns, ordered photos and the newest AI attempt."""
    product = get_product(db, product_id)
    photos = list(
        db.scalars(
            select(Photo)
            .where(Photo.product_id == product.id, Photo.status.in_(ACTIVE_PHOTO_STATUSES))
            .order_by(Photo.sort_index, Photo.id)
        )
    )
    excluded = list(
        db.scalars(
            select(Photo)
            .where(Photo.product_id == product.id, Photo.status == PhotoStatus.EXCLUDED)
            .order_by(Photo.sort_index, Photo.id)
        )
    )
    latest = db.scalar(
        select(AiGeneration)
        .where(AiGeneration.product_id == product.id)
        .order_by(AiGeneration.created_at.desc(), AiGeneration.id.desc())
        .limit(1)
    )
    return ProductDetail(
        product=product, photos=photos, excluded_photos=excluded, latest_generation=latest
    )


def summarise(db: Session, products: list[Product]) -> list[ProductSummary]:
    """Attach photo counts and the primary photo id to a page of products.

    Three small grouped queries regardless of page size — the alternative (one query per
    row) would make a 200-row page 600 round trips.
    """
    if not products:
        return []
    ids = [product.id for product in products]
    totals = dict(
        db.execute(
            select(Photo.product_id, func.count())
            .where(Photo.product_id.in_(ids))
            .group_by(Photo.product_id)
        ).all()
    )
    actives = dict(
        db.execute(
            select(Photo.product_id, func.count())
            .where(
                Photo.product_id.in_(ids),
                Photo.status.in_(ACTIVE_PHOTO_STATUSES),
                Photo.is_qr_boundary.is_(False),
            )
            .group_by(Photo.product_id)
        ).all()
    )
    primaries = dict(
        db.execute(
            select(Photo.product_id, Photo.id).where(
                Photo.product_id.in_(ids),
                Photo.is_primary.is_(True),
                Photo.status.in_(ACTIVE_PHOTO_STATUSES),
            )
        ).all()
    )
    return [
        ProductSummary(
            product=product,
            photo_count=int(totals.get(product.id) or 0),
            active_photo_count=int(actives.get(product.id) or 0),
            primary_photo_id=primaries.get(product.id),
        )
        for product in products
    ]


# --------------------------------------------------------------------------- #
# Write: edits
# --------------------------------------------------------------------------- #
def update_product(db: Session, product_id: int, patch: ProductUpdate) -> Product:
    """Apply a partial edit. Absent keys are left alone; explicit ``null`` clears a field.

    Copy fields are validated *before* they reach the ORM object: a banned term, condition
    claim, packaging promise or unjustified Condition section is a field-mapped ``422``, not a
    silent rewrite. The bare product-code footer is the one exception — it is kept in sync
    automatically because it is derived data, not the operator's prose.
    """
    product = get_product(db, product_id)
    changes = patch.changes()
    if "item_specifics" in changes:
        changes["item_specifics"] = clean_item_specifics(changes["item_specifics"])

    rules = settings_service.seo_rules(db)
    errors = listing_rules.listing_copy_errors(
        title=str(changes["title"] or "") if "title" in changes else (product.title or ""),
        description=(
            str(changes["description"] or "")
            if "description" in changes
            else (product.description or "")
        ),
        brand=changes["brand"] if "brand" in changes else product.brand,
        item_specifics=changes.get("item_specifics", product.item_specifics),
        seo_rules=rules,
        notes=changes["notes"] if "notes" in changes else product.notes,
    )
    if errors:
        raise ValidationAppError(
            "Fix the highlighted listing copy before saving.",
            code=listing_rules.LISTING_COPY_INVALID_CODE,
            details={"product_id": product.id, "fields": errors},
        )

    if "description" in changes or "product_code" in changes:
        current = changes["description"] if "description" in changes else product.description
        body = "" if current is None else str(current)
        code = changes["product_code"] if "product_code" in changes else product.product_code
        if body.strip():
            changes["description"] = listing_rules.sync_product_code(
                body,
                product.product_code,
                code,
                enabled=bool(rules["append_bare_product_code"]),
            )

    for field, value in changes.items():
        setattr(product, field, value)
    if changes:
        product.updated_at = utcnow()
    return product


def clean_item_specifics(raw: dict[str, str] | None) -> dict[str, str]:
    """Drop blank keys and surrounding whitespace before an aspect map reaches eBay."""
    if not raw:
        return {}
    cleaned: dict[str, str] = {}
    for key, value in raw.items():
        aspect = str(key).strip()
        text = str(value).strip()
        if aspect and text:
            cleaned[aspect] = text
    return cleaned


# --------------------------------------------------------------------------- #
# Write: photo order and curation
# --------------------------------------------------------------------------- #
def active_photos(db: Session, product: Product) -> list[Photo]:
    """The product's listing photos in their current order (label shots excluded)."""
    return list(
        db.scalars(
            select(Photo)
            .where(
                Photo.product_id == product.id,
                Photo.status.in_(ACTIVE_PHOTO_STATUSES),
                Photo.is_qr_boundary.is_(False),
            )
            .order_by(Photo.sort_index, Photo.id)
        )
    )


def reorder_photos(db: Session, product_id: int, photo_ids: list[int]) -> list[Photo]:
    """Replace the listing order; index 0 becomes the primary image."""
    product = get_product(db, product_id)
    by_id = {photo.id: photo for photo in active_photos(db, product)}

    duplicates = sorted(pid for pid, count in Counter(photo_ids).items() if count > 1)
    requested = list(dict.fromkeys(photo_ids))
    unknown = [pid for pid in requested if pid not in by_id]
    missing = [pid for pid in by_id if pid not in set(requested)]
    if duplicates or unknown or missing:
        raise ValidationAppError(
            "The photo order must list every active photo exactly once.",
            code="INVALID_PHOTO_ORDER",
            details={
                "product_id": product.id,
                "duplicates": duplicates,
                "unknown": unknown,
                "missing": missing,
                "expected_photo_ids": list(by_id),
            },
        )

    ordered = [by_id[pid] for pid in requested]
    for index, photo in enumerate(ordered):
        photo.sort_index = index
        photo.is_primary = index == 0
    return ordered


def exclude_photo(db: Session, product_id: int, photo_id: int) -> PhotoMutation:
    """Drop a photo from the listing, promoting a new primary if it was the primary."""
    product = get_product(db, product_id)
    photo = get_photo(db, product, photo_id)
    if photo.status is PhotoStatus.EXCLUDED:
        raise ConflictError(
            f"Photo {photo_id} is already excluded.",
            code="PHOTO_ALREADY_EXCLUDED",
            details={"product_id": product.id, "photo_id": photo.id},
        )

    was_primary = photo.is_primary
    photo.status = PhotoStatus.EXCLUDED
    photo.is_primary = False
    promoted = _promote_next_primary(db, product, exclude_id=photo.id) if was_primary else None
    return PhotoMutation(photo=photo, promoted=promoted)


def restore_photo(db: Session, product_id: int, photo_id: int) -> PhotoMutation:
    """Put an excluded photo back at the end of the listing.

    The QR label shot is refused outright: it is a boundary marker for the ingestion
    grouping, never a product photo, and letting it in would publish a picture of a label.
    """
    product = get_product(db, product_id)
    photo = get_photo(db, product, photo_id)
    if photo.is_qr_boundary:
        raise ValidationAppError(
            "The QR label photo can never be part of the listing.",
            code="CANNOT_RESTORE_LABEL_PHOTO",
            details={"product_id": product.id, "photo_id": photo.id},
        )
    if photo.status is not PhotoStatus.EXCLUDED:
        raise ConflictError(
            f"Photo {photo_id} is not excluded.",
            code="PHOTO_NOT_EXCLUDED",
            details={"product_id": product.id, "photo_id": photo.id},
        )

    highest = db.scalar(
        select(func.max(Photo.sort_index)).where(
            Photo.product_id == product.id, Photo.status.in_(ACTIVE_PHOTO_STATUSES)
        )
    )
    photo.status = PhotoStatus.INGESTED
    photo.sort_index = (highest if highest is not None else -1) + 1
    photo.is_primary = not _has_primary(db, product)
    return PhotoMutation(photo=photo)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def normalise_pagination(page: int, page_size: int) -> tuple[int, int]:
    """Clamp pagination into a sane window (the API also guards this via ``Query``)."""
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))
    return page, page_size


def _normalise_sort(sort: str) -> SortKey:
    key = (sort or DEFAULT_SORT).strip().lower()
    if key not in _SORT_ORDERS:
        raise ValidationAppError(
            f"Unknown sort option {sort!r}.",
            code="INVALID_SORT",
            details={"sort": sort, "allowed": list(SORT_KEYS)},
        )
    return cast(SortKey, key)


def _search_clause(q: str | None) -> ColumnElement[bool] | None:
    """Case-insensitive substring match over the four human-searchable columns."""
    if not q or not q.strip():
        return None
    needle = f"%{q.strip().lower()}%"
    return or_(
        func.lower(Product.sku_code).like(needle),
        func.lower(func.coalesce(Product.title, "")).like(needle),
        func.lower(func.coalesce(Product.brand, "")).like(needle),
        func.lower(func.coalesce(Product.product_code, "")).like(needle),
    )


def _count(db: Session, *conditions: ColumnElement[bool]) -> int:
    return int(db.scalar(select(func.count()).select_from(Product).where(*conditions)) or 0)


def _has_primary(db: Session, product: Product) -> bool:
    return (
        db.scalar(
            select(Photo.id)
            .where(
                Photo.product_id == product.id,
                Photo.status.in_(ACTIVE_PHOTO_STATUSES),
                Photo.is_primary.is_(True),
            )
            .limit(1)
        )
        is not None
    )


def _promote_next_primary(db: Session, product: Product, *, exclude_id: int) -> Photo | None:
    """Make the first remaining active photo primary; ``None`` when nothing is left."""
    successor = db.scalar(
        select(Photo)
        .where(
            Photo.product_id == product.id,
            Photo.status.in_(ACTIVE_PHOTO_STATUSES),
            Photo.is_qr_boundary.is_(False),
            Photo.id != exclude_id,
        )
        .order_by(Photo.sort_index, Photo.id)
        .limit(1)
    )
    if successor is None:
        return None
    successor.is_primary = True
    return successor


__all__ = [
    "ACTIVE_PHOTO_STATUSES",
    "DEFAULT_PAGE_SIZE",
    "DEFAULT_SORT",
    "MAX_PAGE_SIZE",
    "SORT_KEYS",
    "PhotoMutation",
    "ProductDetail",
    "ProductSummary",
    "QueueCounts",
    "ReviewQueue",
    "active_photos",
    "clean_item_specifics",
    "exclude_photo",
    "get_photo",
    "get_product",
    "get_product_detail",
    "get_review_queue",
    "list_products",
    "normalise_pagination",
    "queue_counts",
    "reorder_photos",
    "restore_photo",
    "summarise",
    "update_product",
]
