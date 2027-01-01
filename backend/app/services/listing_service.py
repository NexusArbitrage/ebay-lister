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
* **Photo curation** — :func:`exclude_photo` / :func:`restore_photo` / :func:`delete_photo`
  move a photo between ``INGESTED`` and ``EXCLUDED`` or remove it, and
  :func:`rotate_photo` / :func:`crop_photo` rewrite the archived pixels in place. All active
  photos are kept freshly sequenced (``sort_index`` 0..n-1, ``is_primary`` iff index 0) so the
  review queue, the AI provider and the eBay mapper all read the same order.
* **Draft removal** — :func:`delete_draft` hard-deletes a ``DRAFT`` that will never be listed
  and hands its SKU back to ``GENERATED``, so the printed label can be scanned again. It is the
  only place a product row is ever removed; anything eBay or Vinted already knows about is
  refused, because that history has to outlive the draft.

Nothing here touches R2, eBay or Gemini: Step 5 is entirely local.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationAppError
from app.core.paths import DataPaths, get_data_paths
from app.db.base import utcnow
from app.db.enums import PhotoStatus, ProductStatus, SkuStatus
from app.models.ai import AiGeneration
from app.models.ebay import ProductListing
from app.models.photo import Photo
from app.models.product import Product, ProductStatusHistory
from app.models.publish import PublishItem
from app.models.sku import Sku
from app.models.vinted import VintedListing
from app.schemas.product import ProductUpdate
from app.services import image_service, listing_rules, pricing, settings_service
from app.services.ebay import metadata, taxonomy
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayError
from app.services.ebay.factory import get_ebay_client

DEFAULT_PAGE_SIZE: Final = 25
MAX_PAGE_SIZE: Final = 200

#: Photo statuses that belong to the listing. ``EXCLUDED`` and the upload-failure states do
#: not, which is what makes "at least one photo" a meaningful approval rule.
ACTIVE_PHOTO_STATUSES: Final = (PhotoStatus.INGESTED, PhotoStatus.UPLOADED)

#: Statuses in which the photo set is frozen: eBay may already hold the image URLs, so a
#: rotate/crop/delete/reorder would desync the live listing. ``DRAFT``, ``APPROVED`` and
#: ``PUBLISH_FAILED`` stay editable (a failed publish can be fixed and retried).
LOCKED_PHOTO_STATUSES: Final = (
    ProductStatus.PUBLISHING,
    ProductStatus.PUBLISHED,
    ProductStatus.SOLD,
    ProductStatus.ENDED,
    ProductStatus.ARCHIVED,
)

#: History reason used when removing the last photo sends an APPROVED product back to DRAFT.
AUTO_UNAPPROVE_REASON: Final = "All listing photos removed; product returned to DRAFT"

#: Statuses in which the category is frozen: the live listing (or its history) already names
#: a category, so a chip swap would desync it. Same five as the locked photo set.
LOCKED_CATEGORY_STATUSES: Final = LOCKED_PHOTO_STATUSES

#: Statuses in which the seller's "Notes for AI" may still be edited. Once the item is
#: published (or on its way out), the notes that shaped the live copy are frozen with it.
EDITABLE_NOTES_STATUSES: Final = (
    ProductStatus.DRAFT,
    ProductStatus.APPROVED,
    ProductStatus.PUBLISH_FAILED,
)

#: Statuses in which the listing quantity may still be edited from the Review Queue. From
#: ``PUBLISHING`` on, eBay/Inventory own the synced stock figure, so a local-only PATCH would
#: silently drift from what shoppers can buy — those change stock through the Inventory tab.
QUANTITY_EDITABLE_STATUSES: Final = EDITABLE_NOTES_STATUSES

#: Statuses a product may be hard-deleted from. Only ``DRAFT``: every other status is either a
#: promise to eBay/Vinted (``APPROVED`` onwards) or a record of something that already
#: happened (``PUBLISHED``/``SOLD``/``ENDED``/``ARCHIVED``), and neither may vanish.
DELETABLE_STATUSES: Final = (ProductStatus.DRAFT,)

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
    #: ``Photo.media_version`` of the primary photo — the cache key its media URL needs.
    primary_photo_version: str | None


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
    unapproved: bool = False


@dataclass(frozen=True, slots=True)
class PhotoDetachment:
    """Outcome of a photo leaving the set (ingestion re-homing a duplicate to the tray)."""

    #: Active (``INGESTED``/``UPLOADED``) photos left on the product after the detach.
    photo_count: int
    #: The product's primary image now — index 0 of what is left, ``None`` when nothing is.
    primary: Photo | None = None
    unapproved: bool = False


@dataclass(frozen=True, slots=True)
class PhotoDeletion:
    """Outcome of a delete: the row is gone, so only its id and the status fallout remain."""

    photo_id: int
    unapproved: bool = False


@dataclass(frozen=True, slots=True)
class DraftPhotoFile:
    """The disk locations of a deleted draft's photo, snapshotted before the row goes away.

    Mirrors ``ingest_service.DeletedPhotoFile``: only primitives, so the unlink can run after
    the delete committed and the ORM row is gone.
    """

    photo_id: int
    stored_path: str


@dataclass(frozen=True, slots=True)
class DraftDeletion:
    """Outcome of deleting a draft: what it freed, and the files to tidy up after the commit."""

    product_id: int
    sku_code: str
    #: True when the SKU went back to ``GENERATED`` and its label can be scanned again.
    sku_freed: bool
    files: list[DraftPhotoFile]
    #: Purely local ``vinted_listings`` drafts deleted with the product (never pushed anywhere).
    vinted_listings_deleted: int = 0


@dataclass(frozen=True, slots=True)
class CategoryAssignment:
    """Outcome of a chip swap / manual category set: the product plus non-fatal warnings."""

    product: Product
    warnings: tuple[str, ...] = ()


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
    has_bin: bool | None = None,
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
        # Normalise both sides in SQL so legacy rows (" bin-1 ") still match "BIN-1".
        conditions.append(
            func.upper(func.trim(Product.storage_bin)) == storage_bin.strip().upper()
        )
    if has_bin is True:
        conditions.append(func.trim(func.coalesce(Product.storage_bin, "")) != "")
    elif has_bin is False:
        # Whitespace-only labels count as unassigned, matching the bin normaliser.
        conditions.append(func.trim(func.coalesce(Product.storage_bin, "")) == "")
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


def missing_ai_products(db: Session) -> list[tuple[int, str]]:
    """Every ``DRAFT`` product without AI copy, oldest first, across all pages.

    This is the selection behind the bulk "Generate AI for all missing drafts" button: the
    same predicate as ``draft_missing_ai_count``, returned as ``(product_id, sku_code)`` so
    the batch result panel can label each row. No filter (search/bin) narrows it.
    """
    rows = db.execute(
        select(Product.id, Product.sku_code)
        .where(Product.status == ProductStatus.DRAFT, Product.ai_generated_at.is_(None))
        .order_by(Product.created_at.asc(), Product.id.asc())
    ).all()
    return [(int(row[0]), str(row[1])) for row in rows]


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
    # The primary photo is fetched whole: the row carries the content version the media URL
    # needs as its cache key (``Photo.media_version``), not just the id.
    primaries = {
        photo.product_id: photo
        for photo in db.scalars(
            select(Photo).where(
                Photo.product_id.in_(ids),
                Photo.is_primary.is_(True),
                Photo.status.in_(ACTIVE_PHOTO_STATUSES),
            )
        )
    }
    summaries: list[ProductSummary] = []
    for product in products:
        primary = primaries.get(product.id)
        summaries.append(
            ProductSummary(
                product=product,
                photo_count=int(totals.get(product.id) or 0),
                active_photo_count=int(actives.get(product.id) or 0),
                primary_photo_id=primary.id if primary is not None else None,
                primary_photo_version=(
                    primary.media_version if primary is not None else None
                ),
            )
        )
    return summaries


# --------------------------------------------------------------------------- #
# Write: edits
# --------------------------------------------------------------------------- #
def update_product(db: Session, product_id: int, patch: ProductUpdate) -> Product:
    """Apply a partial edit. Absent keys are left alone; explicit ``null`` clears a field.

    Copy fields are validated *before* they reach the ORM object: a banned term, condition
    claim, packaging promise or unjustified Condition section is a field-mapped ``422``, not a
    silent rewrite. The bare product-code footer is the one exception — it is kept in sync
    automatically because it is derived data, not the operator's prose.

    An *empty* description is refused only when the patch writes the description: a notes,
    bin or cost edit on a draft that has no copy yet is applied untouched, because the draft
    is still waiting for the AI pass (or the operator) to write one.
    """
    product = get_product(db, product_id)
    changes = patch.changes()
    if "notes" in changes and product.status not in EDITABLE_NOTES_STATUSES:
        # The editor sends every field on a save, so an *unchanged* notes value rides along
        # with any other edit to a live listing; only a real change is refused. The unchanged
        # key is dropped so the locked record is not rewritten.
        if (changes["notes"] or "").strip() != (product.notes or "").strip():
            raise ConflictError(
                "Notes for AI are locked once the product is published or archived.",
                code="PRODUCT_NOTES_LOCKED",
                details={"product_id": product.id, "status": product.status.value},
            )
        changes.pop("notes")
    if "quantity" in changes and product.status not in QUANTITY_EDITABLE_STATUSES:
        # Same carve-out as notes: the editor posts the whole form, so an unchanged quantity
        # rides along with another edit; a real change on a live listing is refused here,
        # because eBay/Inventory hold the synced number (see the Inventory tab for live stock).
        if changes["quantity"] != product.quantity:
            raise ConflictError(
                "Quantity is locked once the product is live — change it in Inventory.",
                code="PRODUCT_QUANTITY_LOCKED",
                details={
                    "product_id": product.id,
                    "status": product.status.value,
                    "quantity": product.quantity,
                },
            )
        changes.pop("quantity")
    if "item_specifics" in changes:
        changes["item_specifics"] = clean_item_specifics(changes["item_specifics"])
    if "category_id" in changes:
        # A human edit through the review form is a manual decision: grounding never overwrites
        # it, and a cleared category becomes auto-assignable again.
        changes["category_source"] = (
            "manual" if str(changes["category_id"] or "").strip() else None
        )
    if "ad_rate_pct" in changes:
        # Promoted Listings bounds are checked before anything is stored: eBay's minimum is 2%,
        # 0 is the explicit opt-out and NULL inherits the account default (0 eBay calls here).
        error = pricing.ad_rate_pct_error(changes["ad_rate_pct"])
        if error is not None:
            raise ValidationAppError(
                "The Promoted Listings ad rate is out of range.",
                code=pricing.AD_RATE_OUT_OF_RANGE_CODE,
                details={"product_id": product.id, "fields": {"ad_rate_pct": error}},
            )
        changes["ad_rate_pct"] = pricing.normalise_ad_rate_pct(changes["ad_rate_pct"])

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
        product_code=(
            changes["product_code"] if "product_code" in changes else product.product_code
        ),
        category_name=(
            changes["category_name"] if "category_name" in changes else product.category_name
        ),
        # A notes/bin/cost PATCH never touches the prose: the "a description is required" rule
        # belongs to the write that sets or clears the description (the editor's Save sends the
        # whole form), to Approve and to publishing. A brand-new draft stays saveable for its
        # metadata so "Generate AI" can fill the copy it does not have yet.
        require_description="description" in changes,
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

    if "category_id" in changes and "item_specifics" not in changes:
        # Decision 5 (partial edit): a category change with no specifics in the payload filters
        # the stored aspects to the new leaf's list + Brand/MPN when that leaf is cached.
        old_category = (product.category_id or "").strip()
        new_category = str(changes["category_id"] or "").strip()
        if new_category and new_category != old_category:
            constraints = taxonomy.constraints_for(db, new_category)
            if constraints:
                changes["item_specifics"] = taxonomy.canonicalise_specifics(
                    constraints,
                    taxonomy.filter_specifics_to_category(constraints, product.item_specifics),
                )

    for field, value in changes.items():
        setattr(product, field, value)
    if changes:
        product.updated_at = utcnow()
    return product


def assign_category(
    db: Session,
    product_id: int,
    *,
    category_id: str,
    category_name: str | None = None,
    category_path: str | None = None,
    ebay_client: EbayClient | None = None,
    settings: Settings | None = None,
) -> CategoryAssignment:
    """Set the category from a chip swap / manual pick (``POST /products/{id}/category``).

    Marks the category ``manual`` (grounding never overwrites it), refuses locked statuses
    (``409 PRODUCT_CATEGORY_LOCKED``) and a cached parent category (``422 CATEGORY_NOT_LEAF``).
    On a real change it filters item specifics to the new leaf's cached aspects + Brand/MPN,
    warms that leaf's aspects/conditions on demand (≤ 1 call each, non-fatal warnings) and
    maps an already-chosen condition onto the new category's permitted grades.
    """
    product = get_product(db, product_id)
    if product.status in LOCKED_CATEGORY_STATUSES:
        raise ConflictError(
            f"The category cannot be changed while the product is {product.status.value}.",
            code="PRODUCT_CATEGORY_LOCKED",
            details={"product_id": product.id, "status": product.status.value},
        )
    code = str(category_id or "").strip()
    if not code:
        raise ValidationAppError(
            "Send an eBay category id.",
            code="CATEGORY_INVALID",
            details={"fields": {"category_id": "Pick a leaf eBay category."}},
        )
    cached = taxonomy.get_category(db, code)
    if cached is not None and not cached.is_leaf:
        raise ValidationAppError(
            f"Category {code} has sub-categories; choose a leaf category.",
            code="CATEGORY_NOT_LEAF",
            details={"category_id": code},
        )

    resolved = settings or get_settings()
    warnings: list[str] = []
    changed = code != (product.category_id or "").strip()
    product.category_id = code
    product.category_name = (
        (category_name or "").strip() or (cached.name if cached is not None else None)
    )
    product.category_path = (
        (category_path or "").strip() or (cached.full_path if cached is not None else None)
    )
    product.category_source = "manual"

    client = ebay_client
    if client is None and resolved.ebay_configured:
        client = get_ebay_client(resolved)

    if changed:
        if (
            client is not None
            and resolved.ebay_configured
            and not taxonomy.get_cached_aspects(db, code)
        ):
            try:
                tree_id = taxonomy.resolve_tree_id(db, client, settings=resolved)
                taxonomy.sync_category_aspects(
                    db, client, [code], tree_id=tree_id, settings=resolved
                )
                db.flush()
            except (EbayError, ValidationAppError) as exc:
                warnings.append(
                    f"eBay's item specifics for category {code} could not be fetched ({exc})."
                )
        constraints = taxonomy.constraints_for(db, code)
        if constraints:
            product.item_specifics = taxonomy.canonicalise_specifics(
                constraints,
                taxonomy.filter_specifics_to_category(constraints, product.item_specifics),
            )
        has_condition = bool((product.condition_code or "").strip())
        if has_condition and client is not None and resolved.ebay_configured:
            try:
                options = metadata.get_item_conditions(
                    client, code, settings=resolved, db=db
                )
            except (EbayError, ValidationAppError) as exc:
                options = []
                warnings.append(
                    f"eBay's condition list for category {code} is unavailable ({exc})."
                )
            if options:
                from app.services import ai_service

                reconciled, condition_changed = ai_service.reconcile_condition(
                    product.condition_code, options, category_id=code
                )
                if condition_changed and reconciled:
                    warnings.append(
                        f"Condition {product.condition_code} mapped to {reconciled} — "
                        f"category {code} accepts {metadata.describe_conditions(options)}."
                    )
                    product.condition_code = reconciled

    product.updated_at = utcnow()
    return CategoryAssignment(product=product, warnings=tuple(warnings))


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
    _ensure_photos_editable(product)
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
    """Drop a photo from the listing, promoting a new primary if it was the primary.

    Excluding the last active photo of an ``APPROVED`` product sends it back to ``DRAFT``
    (via the shared helper), because an approved listing with no images cannot be published.
    """
    product = get_product(db, product_id)
    _ensure_photos_editable(product)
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
    db.flush()
    remaining = _resequence_active(db, product)
    promoted = remaining[0] if was_primary and remaining else None
    unapproved = _auto_unapprove_without_photos(db, product) is not None
    return PhotoMutation(photo=photo, promoted=promoted, unapproved=unapproved)


def restore_photo(db: Session, product_id: int, photo_id: int) -> PhotoMutation:
    """Put an excluded photo back at the end of the listing.

    The QR label shot is refused outright: it is a boundary marker for the ingestion
    grouping, never a product photo, and letting it in would publish a picture of a label.
    """
    product = get_product(db, product_id)
    _ensure_photos_editable(product)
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
    photo.is_primary = False
    db.flush()
    _resequence_active(db, product)
    return PhotoMutation(photo=photo)


def delete_photo(db: Session, product_id: int, photo_id: int) -> PhotoDeletion:
    """Delete a photo from the product: DB row, local files, and the photo order.

    Deleting the last active photo of an ``APPROVED`` product auto-unapproves it (the
    ``unapproved`` flag tells the UI). Remote R2 objects are deliberately left untouched —
    a deleted photo's cloud copy is harmless and the bucket is never mutated from here.
    """
    product = get_product(db, product_id)
    _ensure_photos_editable(product)
    photo = get_photo(db, product, photo_id)
    if photo.is_qr_boundary:
        raise ValidationAppError(
            "The QR label photo is the grouping marker and cannot be deleted.",
            code="CANNOT_DELETE_LABEL_PHOTO",
            details={"product_id": product.id, "photo_id": photo.id},
        )

    was_active = photo.status in ACTIVE_PHOTO_STATUSES
    db.delete(photo)
    db.flush()
    if was_active:
        _resequence_active(db, product)
        unapproved = _auto_unapprove_without_photos(db, product) is not None
    else:
        unapproved = False

    try:
        image_service.remove_photo_files(photo, paths=get_data_paths())
    except Exception:  # pragma: no cover - file cleanup is best effort
        image_service.logger.warning("Could not remove local files for photo %s", photo_id)
    return PhotoDeletion(photo_id=photo_id, unapproved=unapproved)


def resequence_after_photo_detached(db: Session, product: Product) -> PhotoDetachment:
    """Tidy a product after one of its photos was re-homed elsewhere (ingestion's allow-orphan).

    The caller owns the detach — it has already cleared ``photo.product_id`` / ``photo.status``
    and flushed, so the photo is invisible to :func:`active_photos` by the time this runs. What
    is left is put back in order (``sort_index`` 0..n-1, index 0 the one primary) and an
    ``APPROVED`` product that just lost its last active photo drops back to ``DRAFT``, exactly
    as :func:`exclude_photo` and :func:`delete_photo` do.

    An ``EXCLUDED`` photo never took part in the ordering, so detaching one changes neither the
    sequence nor the primary: the same rows come back untouched and no status transition fires
    as long as another active photo remains.
    """
    db.flush()
    ordered = _resequence_active(db, product)
    unapproved = _auto_unapprove_without_photos(db, product) is not None
    return PhotoDetachment(
        photo_count=len(ordered),
        primary=ordered[0] if ordered else None,
        unapproved=unapproved,
    )


def delete_draft(db: Session, product_id: int) -> DraftDeletion:
    """Hard-delete a ``DRAFT`` product: its rows, its local files, and the SKU it was holding.

    Only a draft may go. ``APPROVED`` and everything after it is either a promise to eBay/Vinted
    or the record of something that already happened, so those are ``409`` (send an approved
    item back to review first). Three independent guards keep the delete local:

    * eBay — a listing id, an offer id, a ``product_listings`` row or a ``publish_items`` row
      means eBay (or its audit trail) has seen this item;
    * Vinted — a ``vinted_listings`` row with ``dotb_item_id``, ``vinted_id`` or ``schedule_id``
      set lives outside this database, so the draft cannot be dropped from under it.

    A ``vinted_listings`` row that is still purely local (nothing in Dotb, nothing on Vinted) is
    deleted with the product rather than left behind as an orphan with ``product_id = NULL``.
    The SKU goes back to ``GENERATED`` with ``assigned_at`` cleared: the label is a physical
    sticker, so the code has to become scannable again instead of being retired.

    The caller owns the transaction and the file cleanup: nothing is unlinked here, so a
    rolled-back delete leaves every file in place (see :func:`remove_deleted_draft_files`).
    """
    product = get_product(db, product_id)
    if product.status not in DELETABLE_STATUSES:
        raise ConflictError(
            f"Product {product.id} is {product.status.value}; only a DRAFT can be deleted.",
            code="INVALID_STATUS_TRANSITION",
            details={
                "product_id": product.id,
                "status": product.status.value,
                "expected": ProductStatus.DRAFT.value,
            },
        )
    _ensure_draft_is_local(db, product)
    local_vinted = _local_vinted_drafts(db, product)

    sku_code = product.sku_code
    files = [
        DraftPhotoFile(photo_id=photo.id, stored_path=photo.stored_path)
        for photo in db.scalars(
            select(Photo).where(Photo.product_id == product.id).order_by(Photo.id)
        )
    ]

    # Free the label first: the SKU row outlives the product it was bound to.
    sku = db.get(Sku, product.sku_id)
    sku_freed = sku is not None
    if sku is not None:
        sku.status = SkuStatus.GENERATED
        sku.assigned_at = None

    for row in local_vinted:
        db.delete(row)
    db.delete(product)
    db.flush()
    return DraftDeletion(
        product_id=product_id,
        sku_code=sku_code,
        sku_freed=sku_freed,
        files=files,
        vinted_listings_deleted=len(local_vinted),
    )


def remove_deleted_draft_files(
    files: Sequence[DraftPhotoFile], *, paths: DataPaths | None = None
) -> int:
    """Best-effort unlink of a deleted draft's photos; returns the failure count.

    Only ever called *after* the transaction committed: a rolled-back delete keeps its archive
    copies, thumbnails and vision copies on disk. R2 objects are never touched — a draft has
    normally uploaded nothing, and the bucket is not mutated from here.
    """
    resolved = paths or get_data_paths()
    failed = 0
    for entry in files:
        try:
            image_service.remove_photo_artifacts(
                resolved, photo_id=entry.photo_id, stored_path=entry.stored_path
            )
        except Exception:  # noqa: BLE001 - cleanup must never fail the request
            failed += 1
            image_service.logger.warning(
                "Could not remove local files for deleted draft photo %s",
                entry.photo_id,
                exc_info=True,
            )
    return failed


def _ensure_draft_is_local(db: Session, product: Product) -> None:
    """Refuse a draft eBay already holds — the listing or its publish trail must survive."""
    listing_rows = _count_rows(db, ProductListing, product.id)
    publish_rows = _count_rows(db, PublishItem, product.id)
    if product.ebay_listing_id or product.ebay_offer_id or listing_rows or publish_rows:
        raise ConflictError(
            "eBay already holds this item, so the draft cannot be deleted — archive it instead.",
            code="DRAFT_HAS_EBAY_PRESENCE",
            details={
                "product_id": product.id,
                "ebay_listing_id": product.ebay_listing_id,
                "ebay_offer_id": product.ebay_offer_id,
                "listing_rows": listing_rows,
                "publish_items": publish_rows,
            },
        )


def _local_vinted_drafts(db: Session, product: Product) -> list[VintedListing]:
    """The product's Vinted drafts that exist only here; a pushed one is a ``409``."""
    rows = list(
        db.scalars(
            select(VintedListing)
            .where(VintedListing.product_id == product.id)
            .order_by(VintedListing.id)
        )
    )
    pushed = [
        row for row in rows if row.dotb_item_id or row.vinted_id is not None or row.schedule_id
    ]
    if pushed:
        raise ConflictError(
            "A Vinted listing for this draft has already been pushed — delete that listing first.",
            code="DRAFT_HAS_VINTED_PRESENCE",
            details={"product_id": product.id, "listing_ids": [row.id for row in pushed]},
        )
    return rows


def _count_rows(db: Session, model: type[Any], product_id: int) -> int:
    """How many ``model`` rows point at this product (one cheap ``COUNT``)."""
    column = model.product_id
    return db.scalar(select(func.count()).select_from(model).where(column == product_id)) or 0


def rotate_photo(db: Session, product_id: int, photo_id: int, degrees: int) -> Photo:
    """Rotate an active listing photo clockwise by ``degrees`` and bump its revision."""
    product = get_product(db, product_id)
    _ensure_photos_editable(product)
    photo = _get_editable_photo(db, product, photo_id)
    return _apply_photo_edit(photo, rotate_degrees=degrees)


def crop_photo(
    db: Session,
    product_id: int,
    photo_id: int,
    *,
    x: int,
    y: int,
    width: int,
    height: int,
) -> Photo:
    """Crop an active listing photo to ``(x, y, width, height)`` in processed pixels."""
    product = get_product(db, product_id)
    _ensure_photos_editable(product)
    photo = _get_editable_photo(db, product, photo_id)
    box = (x, y, x + width, y + height)
    if photo.width and photo.height:
        try:
            box = image_service.clamp_crop_box((photo.width, photo.height), box)
        except image_service.ImageValidationError as exc:
            raise ValidationAppError(
                str(exc),
                code="INVALID_CROP_BOX",
                details={
                    "product_id": product.id,
                    "photo_id": photo.id,
                    "x": x,
                    "y": y,
                    "width": width,
                    "height": height,
                    "image_width": photo.width,
                    "image_height": photo.height,
                },
            ) from exc
    return _apply_photo_edit(photo, crop_box=box)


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


def _ensure_photos_editable(product: Product) -> None:
    """Raise ``409 PRODUCT_PHOTOS_LOCKED`` when the photo set is frozen by publication."""
    if product.status in LOCKED_PHOTO_STATUSES:
        raise ConflictError(
            f"Photos cannot be changed while the product is {product.status.value}.",
            code="PRODUCT_PHOTOS_LOCKED",
            details={"product_id": product.id, "status": product.status.value},
        )


def _resequence_active(db: Session, product: Product) -> list[Photo]:
    """Order active photos 0..n-1 and make index 0 the one and only primary.

    Every ordering consumer (review queue, ``active_photos``, the AI provider and the eBay
    mapper) reads ``(sort_index, id)``, so keeping ``is_primary`` equal to "is at index 0"
    is what makes those views agree. Runs a fresh query, so callers must ``flush()`` first.
    """
    ordered = active_photos(db, product)
    for index, photo in enumerate(ordered):
        photo.sort_index = index
        photo.is_primary = index == 0
    return ordered


def _auto_unapprove_without_photos(db: Session, product: Product) -> ProductStatusHistory | None:
    """Send an ``APPROVED`` product back to ``DRAFT`` once it has no active photos left.

    Shared by :func:`exclude_photo` and :func:`delete_photo`: an approved listing with no
    image would fail publication, so the status follows the photo set. Returns the history
    row when a transition happened, ``None`` otherwise.
    """
    if product.status is not ProductStatus.APPROVED:
        return None
    remaining = db.scalar(
        select(Photo.id)
        .where(
            Photo.product_id == product.id,
            Photo.status.in_(ACTIVE_PHOTO_STATUSES),
            Photo.is_qr_boundary.is_(False),
        )
        .limit(1)
    )
    if remaining is not None:
        return None
    # Local import: approval_service imports this module at top level.
    from app.services import approval_service

    return approval_service.record_status(
        db, product, ProductStatus.DRAFT, reason=AUTO_UNAPPROVE_REASON
    )


def _get_editable_photo(db: Session, product: Product, photo_id: int) -> Photo:
    """Fetch a photo that may be rotated/cropped: active listing photos only."""
    photo = get_photo(db, product, photo_id)
    if photo.is_qr_boundary:
        raise ValidationAppError(
            "The QR label photo is the grouping marker and cannot be edited.",
            code="CANNOT_EDIT_LABEL_PHOTO",
            details={"product_id": product.id, "photo_id": photo.id},
        )
    if photo.status not in ACTIVE_PHOTO_STATUSES:
        raise ConflictError(
            f"Photo {photo_id} is not part of the listing.",
            code="PHOTO_NOT_ACTIVE",
            details={"product_id": product.id, "photo_id": photo.id},
        )
    return photo


def _apply_photo_edit(
    photo: Photo,
    *,
    rotate_degrees: int | None = None,
    crop_box: tuple[int, int, int, int] | None = None,
) -> Photo:
    paths = get_data_paths()
    if not image_service.processed_file(paths, photo.stored_path).is_file():
        raise NotFoundError(
            f"Image file for photo {photo.id} is missing on disk.",
            code="PHOTO_FILE_MISSING",
            details={"photo_id": photo.id},
        )
    try:
        image_service.transform_processed_photo(
            photo, rotate_degrees=rotate_degrees, crop_box=crop_box, paths=paths
        )
    except image_service.ImageValidationError as exc:
        raise ValidationAppError(
            f"Photo {photo.id} could not be edited: {exc}",
            code="PHOTO_EDIT_FAILED",
            details={"photo_id": photo.id},
        ) from exc
    return photo


__all__ = [
    "ACTIVE_PHOTO_STATUSES",
    "AUTO_UNAPPROVE_REASON",
    "DEFAULT_PAGE_SIZE",
    "DEFAULT_SORT",
    "EDITABLE_NOTES_STATUSES",
    "LOCKED_CATEGORY_STATUSES",
    "LOCKED_PHOTO_STATUSES",
    "MAX_PAGE_SIZE",
    "QUANTITY_EDITABLE_STATUSES",
    "SORT_KEYS",
    "CategoryAssignment",
    "PhotoDeletion",
    "PhotoMutation",
    "ProductDetail",
    "ProductSummary",
    "QueueCounts",
    "ReviewQueue",
    "active_photos",
    "assign_category",
    "clean_item_specifics",
    "crop_photo",
    "delete_photo",
    "exclude_photo",
    "get_photo",
    "get_product",
    "get_product_detail",
    "get_review_queue",
    "list_products",
    "missing_ai_products",
    "normalise_pagination",
    "queue_counts",
    "reorder_photos",
    "restore_photo",
    "rotate_photo",
    "summarise",
    "update_product",
]
