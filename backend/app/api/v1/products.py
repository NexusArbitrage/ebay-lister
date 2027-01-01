"""Product endpoints — the review queue's read/write surface (Module 4, PLAN.md §4.4).

This router is the human half of the pipeline: list what needs attention, edit a draft,
curate its photos, then approve, unapprove, archive or delete it. It is entirely local — no
eBay, R2 or Gemini call happens here (generation lives in :mod:`app.api.v1.ai`).

Every endpoint commits its own transaction. The services mutate ORM objects and rely on
``autoflush=False``, so a response that needs a *fresh* read always commits first and then
re-queries — which is also what makes the UI's reload-after-save genuinely round-trip.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import DbSession, EbayClientDep, SettingsDep
from app.db.enums import ProductStatus
from app.schemas.photo import PhotoRead
from app.schemas.product import (
    AdRateAssignRequest,
    AiGenerationSummary,
    BatchActionResponse,
    BatchApproveRequest,
    BinAssignRequest,
    BinAssignResponse,
    MissingAiIdsResponse,
    PhotoCropRequest,
    PhotoDeleteResponse,
    PhotoMutationResponse,
    PhotoOrderUpdate,
    PhotoRotateRequest,
    PostagePresetAssignRequest,
    ProductActionResponse,
    ProductCategoryRequest,
    ProductCategoryResponse,
    ProductDeleteResponse,
    ProductDetail,
    ProductListItem,
    ProductPage,
    ProductPhotosResponse,
    ProductRead,
    ProductUpdate,
    ReviewQueueCounts,
    ReviewQueueResponse,
    StatusHistoryRead,
)
from app.services import approval_service, batch_service, bin_service, listing_service

router = APIRouter(tags=["products"])

#: Query parameters are described with ``Annotated`` so the defaults stay plain literals.
StatusQuery = Annotated[
    ProductStatus | None,
    Query(description="Omit for everything except ARCHIVED"),
]
SearchQuery = Annotated[str | None, Query(description="Search SKU, title, brand or product code")]
BinQuery = Annotated[
    str | None, Query(description="Exact storage bin (trimmed, case-insensitive)")
]
HasBinQuery = Annotated[bool | None, Query(description="true=has a bin, false=unassigned")]
HasAiQuery = Annotated[bool | None, Query(description="true=has AI copy, false=missing it")]
SortQuery = Annotated[str, Query(description="oldest | newest | updated | title | price")]
PageQuery = Annotated[int, Query(ge=1)]
PageSizeQuery = Annotated[int, Query(ge=1, le=listing_service.MAX_PAGE_SIZE)]


# --------------------------------------------------------------------------- #
# Response builders
# --------------------------------------------------------------------------- #
def _list_item(summary: listing_service.ProductSummary) -> ProductListItem:
    return ProductListItem.from_product(
        summary.product,
        photo_count=summary.photo_count,
        active_photo_count=summary.active_photo_count,
        primary_photo_id=summary.primary_photo_id,
        primary_photo_version=summary.primary_photo_version,
    )


def _detail(detail: listing_service.ProductDetail) -> ProductDetail:
    """Flatten the service dataclass into the API model (``ProductRead`` + extras)."""
    return ProductDetail(
        **ProductRead.model_validate(detail.product).model_dump(),
        photos=[PhotoRead.from_photo(photo) for photo in detail.photos],
        excluded_photos=[PhotoRead.from_photo(photo) for photo in detail.excluded_photos],
        latest_generation=(
            AiGenerationSummary.model_validate(detail.latest_generation)
            if detail.latest_generation is not None
            else None
        ),
        photo_count=detail.photo_count,
        active_photo_count=detail.active_photo_count,
    )


def _active_photos(detail: listing_service.ProductDetail) -> list[PhotoRead]:
    return [PhotoRead.from_photo(photo) for photo in detail.photos]


def _excluded_photos(detail: listing_service.ProductDetail) -> list[PhotoRead]:
    return [PhotoRead.from_photo(photo) for photo in detail.excluded_photos]


def _photos_response(detail: listing_service.ProductDetail) -> ProductPhotosResponse:
    return ProductPhotosResponse(
        product_id=detail.product.id,
        photos=_active_photos(detail),
        excluded_photos=_excluded_photos(detail),
    )


def _mutation_response(
    detail: listing_service.ProductDetail, changed: listing_service.PhotoMutation
) -> PhotoMutationResponse:
    return PhotoMutationResponse(
        product_id=detail.product.id,
        photos=_active_photos(detail),
        excluded_photos=_excluded_photos(detail),
        photo=PhotoRead.from_photo(changed.photo),
        promoted_photo_id=changed.promoted.id if changed.promoted is not None else None,
        unapproved=changed.unapproved,
    )


def _action(outcome: approval_service.ApprovalOutcome) -> ProductActionResponse:
    """A status transition plus the audit row it appended."""
    return ProductActionResponse(
        product=ProductRead.model_validate(outcome.product),
        history=StatusHistoryRead.model_validate(outcome.history),
    )


def _batch(outcome: batch_service.BatchOutcome) -> BatchActionResponse:
    """Flatten a batch ledger into the API model (counts computed once, in the service)."""
    return BatchActionResponse(
        action=outcome.action,
        total=outcome.total,
        succeeded=outcome.succeeded,
        skipped=outcome.skipped,
        failed=outcome.failed,
        results=list(outcome.results),
    )


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #
@router.get(
    "/products",
    response_model=ProductPage,
    summary="List and filter products",
    responses={422: {"description": "Unknown sort option"}},
)
def list_products(
    db: DbSession,
    status: StatusQuery = None,
    q: SearchQuery = None,
    storage_bin: BinQuery = None,
    has_bin: HasBinQuery = None,
    has_ai: HasAiQuery = None,
    sort: SortQuery = listing_service.DEFAULT_SORT,
    page: PageQuery = 1,
    page_size: PageSizeQuery = listing_service.DEFAULT_PAGE_SIZE,
) -> ProductPage:
    """Filtered, paginated products.

    ``status`` is unset by default, which hides ``ARCHIVED`` stock (soft-deleted, not
    deleted). Ask for ``status=ARCHIVED`` explicitly to see it.
    """
    items, total = listing_service.list_products(
        db,
        status=status,
        q=q,
        storage_bin=storage_bin,
        has_bin=has_bin,
        has_ai=has_ai,
        sort=sort,
        page=page,
        page_size=page_size,
    )
    return ProductPage(
        items=[_list_item(summary) for summary in items],
        total=total,
        page=page,
        page_size=page_size,
    )


# Literal bin routes are declared above ``/products/{product_id}`` so "bins" is never parsed
# as a product id (same reason ``/inventory/sync`` precedes ``/inventory/{product_id}``).
@router.get(
    "/products/bins",
    response_model=list[str],
    summary="Distinct storage bins in natural shelf order (0 eBay calls)",
)
def list_storage_bins(db: DbSession) -> list[str]:
    """The autocomplete/filter list: every stored bin, canonicalised and naturally sorted."""
    return bin_service.list_bins(db)


@router.get(
    "/products/missing-ai/ids",
    response_model=MissingAiIdsResponse,
    summary="Ids of every DRAFT product still missing AI copy (0 eBay calls)",
)
def list_missing_ai_ids(db: DbSession) -> MissingAiIdsResponse:
    """The bulk "Generate AI for all missing drafts" selection.

    Deliberately global: no search/bin filter and no page size applies, because the queue
    button works on the whole backlog (the same set the ``No AI`` badge counts). Oldest
    first, so the batch runs in queue order.
    """
    rows = listing_service.missing_ai_products(db)
    return MissingAiIdsResponse(
        product_ids=[product_id for product_id, _ in rows],
        total=len(rows),
        sku_by_id=dict(rows),
    )


@router.post(
    "/products/bins/assign",
    response_model=BinAssignResponse,
    summary="Bulk put-away: move many products to one bin (0 eBay calls)",
    responses={
        404: {"description": "At least one product id does not exist (details.missing_ids)"},
        422: {"description": "Empty id list, more than 500 ids, or a bin over 64 characters"},
    },
)
def assign_storage_bins(payload: BinAssignRequest, db: DbSession) -> BinAssignResponse:
    """Set (or clear with ``null``) the bin on every named product, all-or-nothing.

    Local data only: no eBay call, no status change and no audit row — a shelf position
    changes without the listing changing. Works in every status, including sold/archived.
    """
    outcome = bin_service.assign_bin(db, payload.product_ids, payload.storage_bin)
    db.commit()
    return BinAssignResponse(
        storage_bin=outcome.storage_bin,
        updated_ids=list(outcome.updated_ids),
        unchanged_ids=list(outcome.unchanged_ids),
    )


# Batch routes follow the same ordering rule: literal paths above ``/products/{product_id}``.
@router.post(
    "/products/postage-preset/assign",
    response_model=BatchActionResponse,
    summary="Batch postage preset: assign one parcel class to many products (0 eBay calls)",
    responses={
        422: {"description": "Empty id list, more than 500 ids, or an unknown postage preset"},
    },
)
def assign_postage_preset(
    payload: PostagePresetAssignRequest, db: DbSession
) -> BatchActionResponse:
    """Set (or clear with ``null``) the postage preset on a selection, one SKU at a time.

    Local data only: no eBay call and no status change. Locked statuses (publishing,
    published, sold, ended, archived) and items with a pinned ``fulfillment_policy_id`` are
    reported as skipped rows; one refused item never fails the batch.
    """
    outcome = batch_service.assign_postage_preset(db, payload.product_ids, payload.postage_preset)
    db.commit()
    return _batch(outcome)


@router.post(
    "/products/ad-rate/assign",
    response_model=BatchActionResponse,
    summary="Batch Promoted Listings ad rate: set one rate on many products (0 eBay calls)",
    responses={
        422: {
            "description": (
                "Empty id list, more than 500 ids, or a rate outside 0 / 2.0–100.0 "
                "(details.fields.ad_rate_pct says why)"
            )
        },
    },
)
def assign_ad_rate(payload: AdRateAssignRequest, db: DbSession) -> BatchActionResponse:
    """Set (or clear with ``null``) the ad rate override on a selection, one SKU at a time.

    Local data only: no eBay call and no status change. A live listing's ad is re-rated only by
    the explicit counted Apply action (the inventory drawer or ``POST /marketing/ads``). Locked
    statuses are reported as skipped rows; one refused item never fails the batch.
    """
    outcome = batch_service.assign_ad_rate(db, payload.product_ids, payload.ad_rate_pct)
    db.commit()
    return _batch(outcome)


@router.post(
    "/products/approve-batch",
    response_model=BatchActionResponse,
    summary="Batch approve: validate and approve many DRAFT products",
)
def approve_products(payload: BatchApproveRequest, db: DbSession) -> BatchActionResponse:
    """Validate and approve a selection of drafts, reporting per-SKU outcomes.

    A draft that fails validation comes back as a ``FAILED`` row with the same ``fields`` map
    the single-item approve endpoint uses; the remaining drafts still approve.
    """
    outcome = batch_service.approve_products(db, payload.product_ids)
    db.commit()
    return _batch(outcome)


@router.get(
    "/products/{product_id}",
    response_model=ProductDetail,
    summary="One draft with its photos and latest AI result",
    responses={404: {"description": "No such product"}},
)
def get_product(product_id: int, db: DbSession) -> ProductDetail:
    """Everything the review card renders, in one round trip."""
    return _detail(listing_service.get_product_detail(db, product_id))


@router.get(
    "/review-queue",
    response_model=ReviewQueueResponse,
    summary="Drafts awaiting review, oldest first",
)
def get_review_queue(
    db: DbSession,
    page: PageQuery = 1,
    page_size: PageSizeQuery = listing_service.DEFAULT_PAGE_SIZE,
) -> ReviewQueueResponse:
    """FIFO worklist plus the badge counts (drafts, drafts without AI, approved)."""
    queue = listing_service.get_review_queue(db, page=page, page_size=page_size)
    return ReviewQueueResponse(
        items=[_list_item(summary) for summary in queue.items],
        total=queue.total,
        page=queue.page,
        page_size=queue.page_size,
        counts=ReviewQueueCounts(
            draft_count=queue.counts.draft_count,
            draft_missing_ai_count=queue.counts.draft_missing_ai_count,
            approved_count=queue.counts.approved_count,
        ),
    )


# --------------------------------------------------------------------------- #
# Draft edits
# --------------------------------------------------------------------------- #
@router.patch(
    "/products/{product_id}",
    response_model=ProductDetail,
    summary="Edit a draft",
    responses={
        404: {"description": "No such product"},
        422: {
            "description": (
                "Invalid field value (e.g. a title longer than 80 characters) or copy that "
                "breaks the listing guardrails (details.fields names the offending term)"
            )
        },
    },
)
def update_product(product_id: int, payload: ProductUpdate, db: DbSession) -> ProductDetail:
    """Apply a partial edit and return the refreshed draft.

    ``storage_bin``, ``product_code`` and ``vat_treatment`` are editable in *any* status —
    including after the item is published (plan A3) — because a shelf position (or the VAT
    treatment printed on a future Vinted invoice) changes without the listing changing.
    ``notes`` (the "Notes for AI" field) is editable on ``DRAFT``, ``APPROVED``
    and ``PUBLISH_FAILED`` only; on a published/sold/ended/archived item it is frozen and
    returns ``409 PRODUCT_NOTES_LOCKED``. ``quantity`` follows the same rule
    (``409 PRODUCT_QUANTITY_LOCKED`` once live, pointed at the Inventory tab, because eBay
    and Inventory hold the synced stock figure); an unchanged value rides along with any
    other edit. Copy fields are checked against the same
    guardrails the generator enforces; a rejected edit changes nothing and returns
    ``422 LISTING_COPY_INVALID`` with ``details.fields`` keyed by input name.
    """
    listing_service.update_product(db, product_id, payload)
    db.commit()
    return _detail(listing_service.get_product_detail(db, product_id))


@router.post(
    "/products/{product_id}/category",
    response_model=ProductCategoryResponse,
    summary="Set the category from a chip swap / manual pick",
    responses={
        404: {"description": "No such product"},
        409: {
            "description": (
                "The category is locked while the product is publishing/published/sold/"
                "ended/archived"
            )
        },
        422: {"description": "Empty category id or a parent (non-leaf) category"},
    },
)
def set_product_category(
    product_id: int,
    payload: ProductCategoryRequest,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
) -> ProductCategoryResponse:
    """Apply an eBay-suggested chip (or a typed leaf id) as a **manual** category.

    Grounding never overwrites a manual pick afterwards. On a real change the draft's item
    specifics are filtered to the new leaf's cached aspects plus Brand/MPN, the leaf's aspects
    and condition grades are warmed on demand (≤ 1 call each, non-fatal warnings) and an
    already-chosen condition is mapped onto the new category's permitted grades.
    """
    outcome = listing_service.assign_category(
        db,
        product_id,
        category_id=payload.category_id,
        category_name=payload.category_name,
        category_path=payload.category_path,
        ebay_client=client,
        settings=settings,
    )
    db.commit()
    return ProductCategoryResponse(
        product=ProductRead.model_validate(outcome.product),
        warnings=list(outcome.warnings),
    )


# --------------------------------------------------------------------------- #
# Photo curation
# --------------------------------------------------------------------------- #
@router.put(
    "/products/{product_id}/photos/order",
    response_model=ProductPhotosResponse,
    summary="Replace the photo order (index 0 becomes primary)",
    responses={
        404: {"description": "No such product or photo"},
        409: {"description": "Photos are locked while the product is published/archived"},
        422: {"description": "The order does not list every active photo exactly once"},
    },
)
def reorder_photos(
    product_id: int, payload: PhotoOrderUpdate, db: DbSession
) -> ProductPhotosResponse:
    """A ``PUT`` replaces the order, so it must name every active photo exactly once."""
    listing_service.reorder_photos(db, product_id, payload.photo_ids)
    db.commit()
    return _photos_response(listing_service.get_product_detail(db, product_id))


@router.post(
    "/products/{product_id}/photos/{photo_id}/exclude",
    response_model=PhotoMutationResponse,
    summary="Drop a photo from the listing",
    responses={
        404: {"description": "No such product or photo"},
        409: {
            "description": (
                "The photo is already excluded, or photos are locked while the product is "
                "published/archived"
            )
        },
    },
)
def exclude_photo(product_id: int, photo_id: int, db: DbSession) -> PhotoMutationResponse:
    """Hide the photo; if it was the primary, the next active photo takes over."""
    mutation = listing_service.exclude_photo(db, product_id, photo_id)
    db.commit()
    return _mutation_response(listing_service.get_product_detail(db, product_id), mutation)


@router.post(
    "/products/{product_id}/photos/{photo_id}/restore",
    response_model=PhotoMutationResponse,
    summary="Put an excluded photo back",
    responses={
        404: {"description": "No such product or photo"},
        409: {
            "description": (
                "The photo is not excluded, or photos are locked while the product is "
                "published/archived"
            )
        },
        422: {"description": "The QR label photo can never be part of a listing"},
    },
)
def restore_photo(product_id: int, photo_id: int, db: DbSession) -> PhotoMutationResponse:
    """Restore at the end of the order; becomes primary only if none is left."""
    mutation = listing_service.restore_photo(db, product_id, photo_id)
    db.commit()
    return _mutation_response(listing_service.get_product_detail(db, product_id), mutation)


@router.post(
    "/products/{product_id}/photos/{photo_id}/rotate",
    response_model=PhotoMutationResponse,
    summary="Rotate a photo clockwise by 90/180/270 degrees",
    responses={
        404: {"description": "No such product or photo"},
        409: {
            "description": (
                "The photo is not an active listing photo, or photos are locked while the "
                "product is published/archived"
            )
        },
    },
)
def rotate_photo(
    product_id: int, photo_id: int, payload: PhotoRotateRequest, db: DbSession
) -> PhotoMutationResponse:
    """Rotate the processed pixels in place; the row's revision bumps so caches refresh."""
    photo = listing_service.rotate_photo(db, product_id, photo_id, payload.degrees)
    db.commit()
    return _mutation_response(
        listing_service.get_product_detail(db, product_id),
        listing_service.PhotoMutation(photo=photo),
    )


@router.post(
    "/products/{product_id}/photos/{photo_id}/crop",
    response_model=PhotoMutationResponse,
    summary="Crop a photo to a pixel box",
    responses={
        404: {"description": "No such product or photo"},
        409: {
            "description": (
                "The photo is not an active listing photo, or photos are locked while the "
                "product is published/archived"
            )
        },
        422: {"description": "The crop box does not overlap the image"},
    },
)
def crop_photo(
    product_id: int, photo_id: int, payload: PhotoCropRequest, db: DbSession
) -> PhotoMutationResponse:
    """Crop the processed pixels in place; the row's revision bumps so caches refresh."""
    photo = listing_service.crop_photo(
        db,
        product_id,
        photo_id,
        x=payload.x,
        y=payload.y,
        width=payload.width,
        height=payload.height,
    )
    db.commit()
    return _mutation_response(
        listing_service.get_product_detail(db, product_id),
        listing_service.PhotoMutation(photo=photo),
    )


@router.delete(
    "/products/{product_id}/photos/{photo_id}",
    response_model=PhotoDeleteResponse,
    summary="Delete a photo from a product",
    responses={
        404: {"description": "No such product or photo"},
        409: {"description": "Photos are locked while the product is published/archived"},
        422: {"description": "The QR label photo cannot be deleted"},
    },
)
def delete_photo(product_id: int, photo_id: int, db: DbSession) -> PhotoDeleteResponse:
    """Delete the row and the local files; returns the refreshed photo set.

    Deleting the last active photo of an ``APPROVED`` product sends it back to ``DRAFT`` and
    reports ``unapproved: true``. A photo already uploaded to R2 keeps its remote object.
    """
    deletion = listing_service.delete_photo(db, product_id, photo_id)
    db.commit()
    detail = listing_service.get_product_detail(db, product_id)
    return PhotoDeleteResponse(
        product_id=detail.product.id,
        photos=_active_photos(detail),
        excluded_photos=_excluded_photos(detail),
        deleted_photo_id=deletion.photo_id,
        unapproved=deletion.unapproved,
    )


# --------------------------------------------------------------------------- #
# Status transitions
# --------------------------------------------------------------------------- #
@router.post(
    "/products/{product_id}/approve",
    response_model=ProductActionResponse,
    summary="Approve a draft for publishing",
    responses={
        404: {"description": "No such product"},
        409: {"description": "The product is not a DRAFT"},
        422: {"description": "Validation failed; see details.fields"},
    },
)
def approve_product(product_id: int, db: DbSession) -> ProductActionResponse:
    """Run the §4.4 rules and move the product to ``APPROVED``.

    Failures carry ``details.fields`` keyed by input name so the review form can show each
    message inline; ``storage_bin`` and ``product_code`` are never among them.
    """
    outcome = approval_service.approve_product(db, product_id)
    db.commit()
    return _action(outcome)


@router.post(
    "/products/{product_id}/unapprove",
    response_model=ProductActionResponse,
    summary="Send an approved product back to review",
    responses={
        404: {"description": "No such product"},
        409: {"description": "The product is not APPROVED"},
    },
)
def unapprove_product(product_id: int, db: DbSession) -> ProductActionResponse:
    outcome = approval_service.unapprove_product(db, product_id)
    db.commit()
    return _action(outcome)


@router.post(
    "/products/{product_id}/archive",
    response_model=ProductActionResponse,
    summary="Archive (soft-delete) a product",
    responses={
        404: {"description": "No such product"},
        409: {"description": "The product is already archived"},
    },
)
def archive_product(product_id: int, db: DbSession) -> ProductActionResponse:
    outcome = approval_service.archive_product(db, product_id)
    db.commit()
    return _action(outcome)


@router.get(
    "/products/{product_id}/history",
    response_model=list[StatusHistoryRead],
    summary="Status history for one product",
    responses={404: {"description": "No such product"}},
)
def get_product_history(product_id: int, db: DbSession) -> list[StatusHistoryRead]:
    """Oldest first: the audit trail behind the current status."""
    return [
        StatusHistoryRead.model_validate(entry)
        for entry in approval_service.get_product_history(db, product_id)
    ]


# --------------------------------------------------------------------------- #
# Draft removal
# --------------------------------------------------------------------------- #
@router.delete(
    "/products/{product_id}",
    response_model=ProductDeleteResponse,
    summary="Delete a DRAFT product and free its SKU",
    responses={
        404: {"description": "No such product"},
        409: {
            "description": (
                "Not a DRAFT, or eBay/Vinted already holds the item (pushed Vinted draft)"
            )
        },
    },
)
def delete_product(product_id: int, db: DbSession) -> ProductDeleteResponse:
    """Hard-delete a draft: rows, local photo files, and the SKU it was holding.

    Only ``DRAFT`` may go — an approved or published item is sent back to review or archived
    instead. The SKU returns to ``GENERATED`` so the printed label can be scanned again, and
    the archive copy, thumbnail and vision copy of every photo are unlinked *after* the commit
    succeeds. Purely local Vinted drafts go with the product; a pushed one is a ``409``.
    """
    deletion = listing_service.delete_draft(db, product_id)
    db.commit()
    failed = listing_service.remove_deleted_draft_files(deletion.files)
    return ProductDeleteResponse(
        product_id=deletion.product_id,
        sku_code=deletion.sku_code,
        sku_freed=deletion.sku_freed,
        deleted_photos=len(deletion.files),
        photos_cleaned=len(deletion.files) - failed,
        vinted_listings_deleted=deletion.vinted_listings_deleted,
    )
