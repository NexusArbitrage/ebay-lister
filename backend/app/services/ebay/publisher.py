"""The publisher: estimate → R2 → three chunked bulk stages → per-item ledger.

This is the module that makes PLAN.md's call-efficiency claim true and observable:

* ``estimate`` is pure local arithmetic — ``3 × ⌈N / 25⌉`` eBay calls plus one R2 PUT per
  photo that is not cached yet (and ``⌈promoted / 25⌉`` ad calls only when a Promoted Listings
  campaign is linked, auto-advertise is on and at least one item resolves to a 2%+ rate);
* a **dry run** executes the whole pipeline in memory (validation, policy resolution, payload
  mapping, chunk simulation) and writes ``actual_ebay_calls = estimated_ebay_calls`` while
  making **zero** network calls;
* a **live run** uploads photos, then calls the three bulk endpoints, recording eBay's
  per-item status and errors on ``publish_items`` as it goes (D12). One rejected item never
  aborts the run: the others publish and ``retry-failed`` re-attempts just the failures.

Runs are two-phase so the API can answer ``202`` + a run id (PLAN.md §4): :func:`plan_run`
persists the ledger row, :func:`execute_run` does the work in its own session (safe for a
background thread), and :func:`run_publish` is the synchronous convenience wrapper the tests
and the single-product endpoint use.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError, ConflictError, NotFoundError, ValidationAppError
from app.core.logging import get_logger
from app.core.paths import DataPaths, get_data_paths
from app.db.base import session_scope, utcnow
from app.db.enums import (
    AdStatus,
    OfferStatus,
    PhotoStatus,
    ProductStatus,
    PublishItemStatus,
    PublishRunMode,
    PublishRunStatus,
    PublishStage,
    StatusActor,
)
from app.models.ebay import ProductListing
from app.models.photo import Photo
from app.models.product import Product
from app.models.publish import PublishItem, PublishRun
from app.services import approval_service, image_service, listing_service, pricing
from app.services.ebay import chunking, inventory, mapper, marketing, metadata, offers, taxonomy
from app.services.ebay.bulk import BulkItemResult
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayError, MarketingScopeMissingError
from app.services.storage import ObjectStorage, build_key, get_object_storage, guess_content_type
from app.services.storage.base import StorageError

logger = get_logger("ebay.publisher")

#: Statuses a product may be in when it is named explicitly (a retry targets the failures).
PUBLISHABLE_STATUSES: tuple[ProductStatus, ...] = (
    ProductStatus.APPROVED,
    ProductStatus.PUBLISH_FAILED,
)

#: Runs that may still touch their items: a product queued in one must not be queued twice.
ACTIVE_RUN_STATUSES: tuple[PublishRunStatus, ...] = (
    PublishRunStatus.PENDING,
    PublishRunStatus.RUNNING,
)

#: Reasons recorded on SKIPPED items.
SKIP_ALREADY_PUBLISHED = "Already published."
SKIP_STATUS_TEMPLATE = "{status} products cannot be published."
SKIP_RUN_IN_PROGRESS_TEMPLATE = "Already queued in active publish run #{run_id}."

#: Statuses a run can never leave: executing one again would overwrite its ledger.
TERMINAL_RUN_STATUSES: tuple[PublishRunStatus, ...] = (
    PublishRunStatus.COMPLETED,
    PublishRunStatus.COMPLETED_WITH_ERRORS,
    PublishRunStatus.FAILED,
    PublishRunStatus.CANCELLED,
)

#: Local (non-eBay) failure codes stored in ``publish_items.ebay_errors``.
ERROR_APPROVAL_FAILED = "APPROVAL_VALIDATION_FAILED"
ERROR_IMAGE_UPLOAD = "IMAGE_UPLOAD_FAILED"
ERROR_NO_IMAGES = "NO_IMAGES_TO_PUBLISH"
ERROR_POLICIES = mapper.POLICIES_UNRESOLVED_CODE
ERROR_MAPPING = "PAYLOAD_MAPPING_FAILED"
ERROR_MISSING_OFFER_ID = "OFFER_ID_MISSING"
ERROR_MISSING_LISTING_ID = "LISTING_ID_MISSING"
#: A stored offer could not be updated, so the retry had nothing to publish.
ERROR_OFFER_UPDATE = "OFFER_UPDATE_FAILED"


@dataclass(frozen=True, slots=True)
class PublishEstimate:
    """What a run would cost, in eBay calls and R2 uploads."""

    items: int
    image_uploads: int
    inventory_calls: int
    offer_calls: int
    publish_calls: int
    total_ebay_calls: int
    chunk_size: int
    product_ids: list[int] = field(default_factory=list)
    #: Products that were named but will not be touched, with the reason.
    skipped: list[dict[str, Any]] = field(default_factory=list)
    #: Promoted Listings ``bulk_create_ads_by_inventory_reference`` chunks. ``0`` unless a
    #: campaign is linked, auto-advertise is on and at least one item resolves to a 2%+ rate.
    ad_calls: int = 0


@dataclass(frozen=True, slots=True)
class PublishedItem:
    """One product the publish stage actually got live, with the ids the ad stage needs."""

    product: Product
    offer_id: str
    listing_id: str


@dataclass(frozen=True, slots=True)
class PublishSelection:
    """Eligible products plus everything that was filtered out (and why)."""

    products: list[Product]
    skipped: list[tuple[Product, str]] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Selection & estimate
# --------------------------------------------------------------------------- #
def select_products(
    db: Session,
    *,
    product_ids: list[int] | None = None,
    all_approved: bool = False,
) -> PublishSelection:
    """Resolve the run's product set.

    ``all_approved`` means exactly what it says: every ``APPROVED`` product, oldest first, so
    two consecutive runs publish in a predictable order. Explicit ids are allowed to name a
    ``PUBLISH_FAILED`` product (that is what a retry does); ``PUBLISHED`` and unpublishable
    statuses are recorded as skipped instead of silently ignored.
    """
    unique_ids = list(dict.fromkeys(int(pid) for pid in (product_ids or [])))
    if not unique_ids and not all_approved:
        raise ValidationAppError(
            "Select products to publish, or set all_approved.",
            code="NO_PRODUCTS_SELECTED",
        )

    if all_approved:
        products = list(
            db.scalars(
                select(Product).where(Product.status == ProductStatus.APPROVED).order_by(Product.id)
            )
        )
        if unique_ids:
            # An explicit list narrows the approved set rather than widening it.
            allowed = set(unique_ids)
            products = [product for product in products if product.id in allowed]
        return PublishSelection(products=products)

    eligible: list[Product] = []
    skipped: list[tuple[Product, str]] = []
    for product_id in unique_ids:
        product = listing_service.get_product(db, product_id)
        if product.status is ProductStatus.PUBLISHED:
            skipped.append((product, SKIP_ALREADY_PUBLISHED))
        elif product.status in PUBLISHABLE_STATUSES:
            eligible.append(product)
        else:
            skipped.append((product, SKIP_STATUS_TEMPLATE.format(status=product.status.value)))
    return PublishSelection(products=eligible, skipped=skipped)


def active_run_overlaps(db: Session, product_ids: Sequence[int]) -> dict[int, int]:
    """Map each product id already queued in an active run to the run that owns it.

    Active means ``PENDING`` or ``RUNNING``. Items an in-flight run has already marked
    ``SKIPPED`` are ignored: that run will not touch them, so a product fixed and queued right
    after must not be blocked by the earlier run's leftover row.
    """
    wanted = list(dict.fromkeys(int(product_id) for product_id in product_ids))
    if not wanted:
        return {}
    rows = db.execute(
        select(PublishItem.product_id, PublishItem.run_id)
        .join(PublishRun, PublishRun.id == PublishItem.run_id)
        .where(
            PublishRun.status.in_(ACTIVE_RUN_STATUSES),
            PublishItem.status != PublishItemStatus.SKIPPED,
            PublishItem.product_id.in_(wanted),
        )
        .order_by(PublishItem.run_id)
    ).all()
    overlaps: dict[int, int] = {}
    for product_id, run_id in rows:
        overlaps.setdefault(int(product_id), int(run_id))
    return overlaps


def _without_active_run_overlaps(db: Session, selection: PublishSelection) -> PublishSelection:
    """Drop products an active run is already handling, recording them as skipped.

    ``409 PUBLISH_RUN_IN_PROGRESS`` is raised only when the overlap removes *every* eligible
    product: a partial overlap still makes progress on the rest and names the queued ones in
    ``skipped``.
    """
    overlaps = active_run_overlaps(db, [product.id for product in selection.products])
    if not overlaps:
        return selection
    products: list[Product] = []
    skipped = list(selection.skipped)
    for product in selection.products:
        run_id = overlaps.get(product.id)
        if run_id is None:
            products.append(product)
        else:
            skipped.append((product, SKIP_RUN_IN_PROGRESS_TEMPLATE.format(run_id=run_id)))
    if not products:
        raise ConflictError(
            "These products are already queued in an active publish run.",
            code="PUBLISH_RUN_IN_PROGRESS",
            details={
                "product_ids": [product.id for product in selection.products],
                "run_ids": sorted(set(overlaps.values())),
            },
        )
    return PublishSelection(products=products, skipped=skipped)


def listing_photos(db: Session, product: Product, settings: Settings | None = None) -> list[Photo]:
    """The photos that will be sent to eBay, in order and capped at the image limit."""
    resolved = settings or get_settings()
    ordered = mapper.order_photos_for_listing(listing_service.active_photos(db, product))
    return ordered[: max(1, int(resolved.ebay_max_images_per_listing))]


def pending_image_count(db: Session, product: Product, settings: Settings | None = None) -> int:
    """Photos that still need an R2 PUT (already-hosted ones are free)."""
    return sum(
        1 for photo in listing_photos(db, product, settings) if not (photo.r2_url or "").strip()
    )


def estimate_publish(
    db: Session,
    *,
    product_ids: list[int] | None = None,
    all_approved: bool = False,
    settings: Settings | None = None,
    client: EbayClient | None = None,
) -> PublishEstimate:
    """The banner numbers: items, R2 uploads and **exactly** ``3 × ⌈N/25⌉`` (+ ad) calls."""
    resolved = settings or get_settings()
    selection = select_products(db, product_ids=product_ids, all_approved=all_approved)
    return _estimate_for(db, selection, resolved, client=client)


def ad_guardrail(
    db: Session, settings: Settings, client: EbayClient | None = None
) -> str | None:
    """Why the post-publish ad stage would do nothing, or ``None`` when it would run.

    Every reason here means **0 eBay calls**: auto-advertise is off, no campaign is linked for
    the configured marketplace, or a token exchange already proved the refresh token lacks
    ``sell.marketing``. The estimate and the live stage both read this one function, so they
    can never disagree about whether ad calls will be spent.
    """
    if not marketing.auto_advertise_enabled(db):
        return marketing.REASON_DISABLED
    if not marketing.campaign_ready(db, settings.ebay_marketplace_id):
        return marketing.REASON_NOT_LINKED
    if client is not None and client.auth.has_marketing_scope is False:
        return marketing.REASON_SCOPE_MISSING
    return None


def planned_ad_calls(
    db: Session,
    products: Sequence[Product],
    settings: Settings,
    *,
    chunk_size: int,
    client: EbayClient | None = None,
) -> int:
    """How many ``bulk_create_ads_by_inventory_reference`` chunks a run would spend."""
    if not products or ad_guardrail(db, settings, client) is not None:
        return 0
    defaults = pricing.margin_defaults(db)
    promotable = sum(
        1
        for product in products
        if pricing.effective_ad_rate_pct(product.ad_rate_pct, defaults["ad_rate_percent"])
        is not None
    )
    return chunking.chunk_count(promotable, chunk_size)


def _estimate_for(
    db: Session,
    selection: PublishSelection,
    settings: Settings,
    *,
    client: EbayClient | None = None,
) -> PublishEstimate:
    """Shared by the estimate endpoint and :func:`plan_run` (one definition of the maths)."""
    chunk_size = chunking.resolve_chunk_size(settings)
    items = len(selection.products)
    image_uploads = sum(
        pending_image_count(db, product, settings) for product in selection.products
    )
    inventory_calls = chunking.chunk_count(items, chunk_size)
    offer_calls = chunking.chunk_count(items, chunk_size)
    publish_calls = chunking.chunk_count(items, chunk_size)
    ad_calls = planned_ad_calls(
        db, selection.products, settings, chunk_size=chunk_size, client=client
    )

    return PublishEstimate(
        items=items,
        image_uploads=image_uploads,
        inventory_calls=inventory_calls,
        offer_calls=offer_calls,
        publish_calls=publish_calls,
        total_ebay_calls=inventory_calls + offer_calls + publish_calls + ad_calls,
        chunk_size=chunk_size,
        product_ids=[product.id for product in selection.products],
        skipped=[
            {"product_id": product.id, "sku_code": product.sku_code, "reason": reason}
            for product, reason in selection.skipped
        ],
        ad_calls=ad_calls,
    )


# --------------------------------------------------------------------------- #
# Run creation
# --------------------------------------------------------------------------- #
def plan_run(
    db: Session,
    *,
    product_ids: list[int] | None = None,
    all_approved: bool = False,
    dry_run: bool = False,
    trigger: str = "UI",
    settings: Settings | None = None,
    client: EbayClient | None = None,
) -> PublishRun:
    """Persist the ledger row and its items, without touching R2 or eBay.

    ``trigger`` (``UI`` / ``RETRY``) is stored inside the ``filter`` JSON because Phase 1's
    ``publish_runs`` table has no separate column for it — the ledger stays truthful without a
    migration that Phase 2 would have to undo.
    """
    resolved = settings or get_settings()
    selection = select_products(db, product_ids=product_ids, all_approved=all_approved)
    selection = _without_active_run_overlaps(db, selection)
    if not selection.products and not selection.skipped:
        raise ValidationAppError(
            "There are no approved products to publish yet.",
            code="NO_APPROVED_PRODUCTS",
        )

    estimate = _estimate_for(db, selection, resolved, client=client)
    run = PublishRun(
        mode=PublishRunMode.DRY_RUN if dry_run else PublishRunMode.LIVE,
        status=PublishRunStatus.PENDING,
        request_filter={
            "product_ids": [product.id for product in selection.products],
            "all_approved": bool(all_approved),
            "trigger": trigger,
        },
        requested_product_count=len(selection.products),
        chunk_size=estimate.chunk_size,
        estimated_ebay_calls=estimate.total_ebay_calls,
    )
    db.add(run)
    db.flush()

    for product in selection.products:
        db.add(
            PublishItem(
                run_id=run.id,
                product_id=product.id,
                stage=PublishStage.IMAGE_UPLOAD,
                status=PublishItemStatus.PENDING,
            )
        )
    for product, reason in selection.skipped:
        db.add(
            PublishItem(
                run_id=run.id,
                product_id=product.id,
                stage=PublishStage.DONE,
                status=PublishItemStatus.SKIPPED,
                ebay_errors=[{"code": "SKIPPED", "message": reason}],
                finished_at=utcnow(),
            )
        )
    db.flush()
    logger.info(
        "Planned publish run %s (%s, %s items, %s estimated calls)",
        run.id,
        run.mode.value,
        len(selection.products),
        run.estimated_ebay_calls,
    )
    return run


def run_publish(
    db: Session,
    *,
    product_ids: list[int] | None = None,
    all_approved: bool = False,
    dry_run: bool = False,
    trigger: str = "UI",
    settings: Settings | None = None,
    storage: ObjectStorage | None = None,
    client: EbayClient | None = None,
) -> PublishRun:
    """Plan **and** execute a run in the caller's session (tests, single-product publish)."""
    run = plan_run(
        db,
        product_ids=product_ids,
        all_approved=all_approved,
        dry_run=dry_run,
        trigger=trigger,
        settings=settings,
        client=client,
    )
    return execute_run_in_session(db, run, settings=settings, storage=storage, client=client)


def execute_run(
    run_id: int,
    *,
    settings: Settings | None = None,
    storage: ObjectStorage | None = None,
    client: EbayClient | None = None,
) -> PublishRun:
    """Execute a planned run in its own session — safe to call from a background thread."""
    resolved = settings or get_settings()
    with session_scope() as db:
        run = get_run(db, run_id)
        execute_run_in_session(db, run, settings=resolved, storage=storage, client=client)
        db.flush()
        run_id = run.id
    with session_scope() as db:
        return get_run(db, run_id)


def execute_run_in_session(
    db: Session,
    run: PublishRun,
    *,
    settings: Settings | None = None,
    storage: ObjectStorage | None = None,
    client: EbayClient | None = None,
) -> PublishRun:
    """Validate, upload, publish and finish one run (dry runs never leave the process).

    A run executes **once**. Re-executing a finished run would re-read the meter and overwrite
    ``actual_ebay_calls`` with the calls this second attempt spent — zero, because there is no
    pending item left — which is exactly how a ledger ends up claiming "estimated 3, actual 0"
    after a successful run, so a terminal run is returned untouched instead.
    """
    resolved = settings or get_settings()
    if run.status in TERMINAL_RUN_STATUSES:
        logger.warning(
            "Publish run %s is already %s; not executing it a second time",
            run.id,
            run.status.value,
        )
        return run

    run.status = PublishRunStatus.RUNNING
    run.started_at = run.started_at or utcnow()
    db.flush()

    items = {item.product_id: item for item in run.items}
    pending = [item.product for item in run.items if item.status is PublishItemStatus.PENDING]

    if run.mode is PublishRunMode.DRY_RUN:
        _simulate_dry_run(
            db,
            run,
            items,
            pending,
            settings=resolved,
            storage=storage or get_object_storage(resolved),
        )
        run.ad_summary = _dry_run_ad_summary(db, pending, resolved, client=client)
        run.actual_ebay_calls = run.estimated_ebay_calls
        return _finish_run(db, run)

    active_client = client or EbayClient(resolved)
    # The shared client's meter is process-wide, so a run's ledger records its own delta.
    calls_before = active_client.tracker.api_calls
    try:
        _execute_live(
            db,
            run,
            items,
            pending,
            settings=resolved,
            storage=storage or get_object_storage(resolved),
            client=active_client,
        )
    except Exception as exc:  # noqa: BLE001 - a crashed run must be recorded, not lost
        logger.exception("Publish run %s crashed", run.id)
        return _finish_run(
            db,
            run,
            api_calls=active_client.tracker.api_calls - calls_before,
            failure=str(exc)[:500],
        )
    finally:
        if client is None:
            active_client.close()

    return _finish_run(db, run, api_calls=active_client.tracker.api_calls - calls_before)


# --------------------------------------------------------------------------- #
# Dry run
# --------------------------------------------------------------------------- #
def _simulate_dry_run(
    db: Session,
    run: PublishRun,
    items: dict[int, PublishItem],
    products: list[Product],
    *,
    settings: Settings,
    storage: ObjectStorage,
) -> None:
    """Walk the whole pipeline without a single outbound request.

    Every product is still validated, every policy resolved and both payloads built — so a
    dry run proves the run *would* work, and reports policy/validation problems before the
    owner spends a single call. Image URLs are synthesised from the key the upload stage would
    use (pure string joining), because the photos are not uploaded yet.
    """
    policies: mapper.ResolvedPolicies | None = None
    policy_error: AppError | None = None
    try:
        policies = mapper.resolve_policies(db, settings)
    except AppError as exc:  # remember it, report per item
        policy_error = exc

    for product in products:
        item = items[product.id]
        item.started_at = utcnow()
        errors = approval_service.validate_for_approval(
            db, product, marketplace_id=settings.ebay_marketplace_id
        )
        if errors:
            _fail_item(
                item,
                PublishStage.INVENTORY_ITEM,
                http_status=None,
                code=ERROR_APPROVAL_FAILED,
                message="This product no longer passes approval validation.",
                extra={"fields": errors},
            )
            continue
        if policy_error is not None:
            _fail_item(
                item,
                PublishStage.OFFER,
                http_status=None,
                code=policy_error.code,
                message=policy_error.message,
                extra=policy_error.details,
            )
            continue

        item.stage = PublishStage.INVENTORY_ITEM
        try:
            urls = _planned_image_urls(product, db, settings, storage)
            mapper.build_inventory_item_payload(
                product,
                urls,
                settings=settings,
                aspect_constraints=taxonomy.constraints_for(db, product.category_id or ""),
                conditions=metadata.load_conditions(
                    db, settings.ebay_marketplace_id, product.category_id or ""
                ),
            )
            if policies is None:  # pragma: no cover - policy_error is set instead
                continue
            # Per item, because a postage preset or a pinned policy is a per-item choice.
            product_policies = mapper.policies_for_product(db, product, policies)
            mapper.build_offer_payload(product, product_policies, settings=settings)
        except AppError as exc:
            _fail_item(
                item,
                PublishStage.INVENTORY_ITEM,
                http_status=None,
                code=exc.code,
                message=exc.message,
                extra=exc.details,
            )
            continue
        if not urls:
            _fail_item(
                item,
                PublishStage.IMAGE_UPLOAD,
                http_status=None,
                code=ERROR_NO_IMAGES,
                message="No publishable photo is available for this product.",
            )
            continue

        item.stage = PublishStage.DONE
        item.status = PublishItemStatus.SUCCESS
        item.finished_at = utcnow()


def _planned_image_urls(
    product: Product, db: Session, settings: Settings, storage: ObjectStorage
) -> list[str]:
    """The URLs the upload stage would produce, without uploading anything."""
    urls: list[str] = []
    for photo in listing_photos(db, product, settings):
        cached = (photo.r2_url or "").strip()
        if cached:
            urls.append(cached)
            continue
        key = photo_key(product, photo, settings)
        urls.append(storage.public_url(key))
    return urls


# --------------------------------------------------------------------------- #
# Live run
# --------------------------------------------------------------------------- #
def _execute_live(
    db: Session,
    run: PublishRun,
    items: dict[int, PublishItem],
    products: list[Product],
    *,
    settings: Settings,
    storage: ObjectStorage,
    client: EbayClient,
) -> None:
    """Validation → R2 → inventory → offer → publish, recording every item as we go."""
    valid: list[Product] = []
    for product in products:
        item = items[product.id]
        item.started_at = utcnow()
        item.status = PublishItemStatus.RUNNING
        errors = approval_service.validate_for_approval(
            db, product, marketplace_id=settings.ebay_marketplace_id
        )
        if errors:
            # Stays APPROVED on purpose: a local data problem is fixed by editing the draft,
            # not by moving it to PUBLISH_FAILED (which nothing would move it back from).
            _fail_item(
                item,
                PublishStage.INVENTORY_ITEM,
                http_status=None,
                code=ERROR_APPROVAL_FAILED,
                message="This product no longer passes approval validation.",
                extra={"fields": errors},
            )
            continue
        valid.append(product)

    if not valid:
        return

    try:
        policies = mapper.resolve_policies(db, settings)
    except AppError as exc:
        for product in valid:
            _fail_item(
                items[product.id],
                PublishStage.OFFER,
                http_status=None,
                code=exc.code,
                message=exc.message,
                extra=exc.details,
            )
        return

    ready = _upload_images(db, run, items, valid, settings=settings, storage=storage)
    if not ready:
        return
    surviving = _stage_inventory(db, run, items, ready, settings=settings, client=client)
    if not surviving:
        return
    offered = _stage_offers(
        db, run, items, surviving, policies=policies, settings=settings, client=client
    )
    if not offered:
        return
    published = _stage_publish(db, run, items, offered, settings=settings, client=client)
    if published:
        _stage_adverts(db, run, published, settings=settings, client=client)


def _upload_images(
    db: Session,
    run: PublishRun,
    items: dict[int, PublishItem],
    products: list[Product],
    *,
    settings: Settings,
    storage: ObjectStorage,
) -> list[tuple[Product, list[str]]]:
    """Stage ``IMAGE_UPLOAD``: one R2 PUT per photo that has no ``r2_url`` yet."""
    ready: list[tuple[Product, list[str]]] = []
    for product in products:
        item = items[product.id]
        item.stage = PublishStage.IMAGE_UPLOAD
        approval_service.record_status(
            db,
            product,
            ProductStatus.PUBLISHING,
            reason=f"Publish run #{run.id} started",
            actor=StatusActor.SYSTEM,
        )
        try:
            urls = _upload_product_images(db, product, settings=settings, storage=storage)
        except StorageError as exc:
            _mark_publish_failed(db, product)
            _fail_item(
                item,
                PublishStage.IMAGE_UPLOAD,
                http_status=None,
                code=ERROR_IMAGE_UPLOAD,
                message=str(exc),
            )
            continue
        if not urls:
            _mark_publish_failed(db, product)
            _fail_item(
                item,
                PublishStage.IMAGE_UPLOAD,
                http_status=None,
                code=ERROR_NO_IMAGES,
                message="No publishable photo is available for this product.",
            )
            continue
        ready.append((product, urls))
    return ready


def _upload_product_images(
    db: Session,
    product: Product,
    *,
    settings: Settings,
    storage: ObjectStorage,
) -> list[str]:
    """Upload the product's uncached photos once; cached ones are reused as-is."""
    urls: list[str] = []
    for photo in listing_photos(db, product, settings):
        cached = (photo.r2_url or "").strip()
        if cached:
            urls.append(cached)
            continue
        local_path = photo_path(photo)
        key = photo_key(product, photo, settings)
        url = storage.upload(local_path, key, guess_content_type(local_path))
        photo.r2_key = key
        photo.r2_url = url
        photo.r2_uploaded_at = utcnow()
        photo.status = PhotoStatus.UPLOADED
        urls.append(url)
    return urls


def photo_path(photo: Photo, paths: DataPaths | None = None) -> Path:
    """Absolute path of ``photos.stored_path`` (relative to ``data/processed``)."""
    return image_service.processed_file(paths or get_data_paths(), photo.stored_path)


def photo_key(product: Product, photo: Photo, settings: Settings) -> str:
    """R2 key for one photo: ``{prefix}{sku}/{stored filename}``, versioned after edits.

    The *stored* filename (``02.jpg``, zero-padded, deduped by ingestion) is used rather than
    the camera's original name, so re-uploading after a re-shoot overwrites in place instead
    of littering the bucket with ``IMG_4821.jpg``. Once a photo has been edited in the review
    queue (``revision > 0``) the key carries the revision (``02-r1.jpg``) because R2 objects
    are cached as immutable — overwriting ``02.jpg`` would keep serving the old pixels.
    """
    stored_name = Path(photo.stored_path).name or photo.filename
    revision = int(getattr(photo, "revision", 0) or 0)
    if revision:
        stem, dot, suffix = stored_name.rpartition(".")
        if dot and stem:
            stored_name = f"{stem}-r{revision}.{suffix}"
        else:
            stored_name = f"{stored_name}-r{revision}"
    return build_key(product.sku_code, stored_name, prefix=settings.r2_prefix)


def _stage_inventory(
    db: Session,
    run: PublishRun,
    items: dict[int, PublishItem],
    ready: list[tuple[Product, list[str]]],
    *,
    settings: Settings,
    client: EbayClient,
) -> list[tuple[Product, list[str]]]:
    """Stage ``INVENTORY_ITEM``: one ``bulkCreateOrReplaceInventoryItem`` per ≤25 items.

    Payloads are built per product (not in one comprehension) so a product whose payload
    cannot be built — no SKU, for example — fails on its own row instead of aborting the
    whole run: eBay rejects an entire bulk batch for one bad item anyway, and error
    ``25733`` names no SKU at all.
    """
    mappable: list[tuple[Product, list[str], dict[str, Any]]] = []
    for product, urls in ready:
        try:
            payload = mapper.build_inventory_item_payload(
                product,
                urls,
                settings=settings,
                aspect_constraints=taxonomy.constraints_for(db, product.category_id or ""),
                conditions=metadata.load_conditions(
                    db, settings.ebay_marketplace_id, product.category_id or ""
                ),
            )
        except AppError as exc:
            item = items[product.id]
            _mark_publish_failed(db, product)
            _fail_item(
                item,
                PublishStage.INVENTORY_ITEM,
                http_status=None,
                code=exc.code,
                message=exc.message,
                extra=exc.details,
            )
            continue
        mappable.append((product, urls, payload))

    if not mappable:
        return []

    responses = inventory.bulk_create_or_replace_inventory_item(
        client, [payload for _product, _urls, payload in mappable], chunk_size=run.chunk_size
    )
    results = index_results(responses)

    surviving: list[tuple[Product, list[str]]] = []
    for product, urls, payload in mappable:
        item = items[product.id]
        # Matched on the SKU that was *sent* (trimmed by the mapper), not the stored value.
        result = results.get(str(payload["sku"]))
        _record_result(item, result, PublishStage.INVENTORY_ITEM)
        if result is None or not result.ok:
            _mark_publish_failed(db, product)
            continue
        surviving.append((product, urls))
    return surviving


def _stage_offers(
    db: Session,
    run: PublishRun,
    items: dict[int, PublishItem],
    surviving: list[tuple[Product, list[str]]],
    *,
    policies: mapper.ResolvedPolicies,
    settings: Settings,
    client: EbayClient,
) -> list[tuple[Product, str]]:
    """Stage ``OFFER``: create — or refresh — offers, then keep ``(product, offerId)``.

    A retry almost never starts from nothing: eBay creates an offer as soon as
    ``bulkCreateOffer`` succeeds, so a run that failed at the *publish* stage leaves an offer
    behind, and asking for a second one answers ``25002`` ("Offer entity already exists").
    Two guards cover that:

    * a product that still remembers its ``ebay_offer_id`` is refreshed with a ``PUT``
      **instead** of spending a create call (and is only created again if eBay answers 404);
    * a create that still answers 25002 falls back to :func:`_recover_existing_offer`, which
      looks the offer up by SKU and updates it.

    Either way the id lands on the product *before* :func:`_stage_publish` runs, so a failed
    publish can never lose it.
    """
    mappable: list[tuple[Product, dict[str, Any]]] = []
    for product, _urls in surviving:
        try:
            mappable.append(
                (
                    product,
                    mapper.build_offer_payload(
                        product,
                        mapper.policies_for_product(db, product, policies),
                        settings=settings,
                    ),
                )
            )
        except AppError as exc:
            item = items[product.id]
            _mark_publish_failed(db, product)
            _fail_item(
                item,
                PublishStage.OFFER,
                http_status=None,
                code=exc.code,
                message=exc.message,
                extra=exc.details,
            )

    if not mappable:
        return []

    offered: list[tuple[Product, str]] = []
    pending: list[tuple[Product, dict[str, Any]]] = []
    for product, payload in mappable:
        stored = (product.ebay_offer_id or "").strip()
        if not stored:
            pending.append((product, payload))
            continue
        outcome = _refresh_stored_offer(
            db,
            product,
            payload,
            offer_id=stored,
            item=items[product.id],
            settings=settings,
            client=client,
        )
        if outcome.failed:
            continue
        if outcome.offer_id:
            offered.append((product, outcome.offer_id))
        else:
            # eBay no longer has that offer: fall through and create a fresh one.
            pending.append((product, payload))

    if not pending:
        return offered

    responses = offers.bulk_create_offer(
        client, [payload for _product, payload in pending], chunk_size=run.chunk_size
    )
    results = index_results(responses)

    for product, payload in pending:
        item = items[product.id]
        # Matched on the SKU that was *sent* (trimmed by the mapper), not the stored value.
        result = results.get(str(payload.get("sku") or ""))
        _record_result(item, result, PublishStage.OFFER)
        offer_id = (result.offer_id or "").strip() if result is not None and result.ok else ""
        if not offer_id and result is not None:
            offer_id = _recover_existing_offer(client, payload, result=result, settings=settings)
        if not offer_id:
            _mark_publish_failed(db, product)
            if result is not None and result.ok:
                _fail_item(
                    item,
                    PublishStage.OFFER,
                    http_status=result.status_code,
                    code=ERROR_MISSING_OFFER_ID,
                    message="eBay accepted the offer but returned no offerId.",
                )
            continue

        _store_offer(
            db,
            product,
            offer_id,
            item=item,
            settings=settings,
            raw=dict(result.raw) if result is not None else None,
        )
        offered.append((product, offer_id))
    return offered


@dataclass(frozen=True, slots=True)
class _OfferRefresh:
    """What happened when an offer a previous attempt created was refreshed before publishing."""

    #: The offer id that is now ready to publish (empty when there is nothing to publish).
    offer_id: str = ""
    #: ``True`` when the refresh failed and the reason is already on the ledger row.
    failed: bool = False


def _refresh_stored_offer(
    db: Session,
    product: Product,
    payload: dict[str, Any],
    *,
    offer_id: str,
    item: PublishItem,
    settings: Settings,
    client: EbayClient,
) -> _OfferRefresh:
    """``PUT`` the latest payload over the offer the product still remembers.

    No ``bulkCreateOffer`` call is spent for this product: eBay would reject the SKU with
    ``25002`` because it already has an offer. A ``404`` means the offer is gone from eBay's
    side, so the caller creates a fresh one instead of failing the item; anything else is a
    real failure and is recorded as such.
    """
    try:
        offers.update_offer(client, offer_id, payload)
    except EbayError as exc:
        http_status = getattr(exc, "http_status", None)
        logger.warning("Could not update offer %s for %s: %s", offer_id, product.sku_code, exc)
        if http_status == 404:
            return _OfferRefresh()
        _mark_publish_failed(db, product)
        _fail_item(
            item,
            PublishStage.OFFER,
            http_status=http_status,
            code=ERROR_OFFER_UPDATE,
            message=exc.message,
            extra=exc.details,
        )
        return _OfferRefresh(failed=True)

    logger.info("Refreshed the existing eBay offer %s for %s", offer_id, product.sku_code)
    _store_offer(db, product, offer_id, item=item, settings=settings)
    return _OfferRefresh(offer_id=offer_id)


def _recover_existing_offer(
    client: EbayClient,
    payload: dict[str, Any],
    *,
    result: BulkItemResult,
    settings: Settings,
) -> str:
    """Find and refresh the offer eBay says already exists, or return ``""``.

    This is the one create failure that is *not* a failure: a previous attempt created the
    offer and the run died before the id was stored anywhere. ``GET /sell/inventory/v1/offer``
    names it, a ``PUT`` brings it up to date with the payload this run just built, and the
    publish stage can carry on — so the product publishes instead of waiting for a manual
    offer.

    Every step is allowed to fail quietly: the item keeps eBay's original ``25002`` on its
    ledger row, so a genuinely broken payload is never disguised as "recovered".
    """
    if not offers.is_existing_offer_error(result.errors):
        return ""
    sku = str(payload.get("sku") or "")
    marketplace_id = str(payload.get("marketplaceId") or settings.ebay_marketplace_id)
    try:
        offer_id = offers.find_offer_id(client, sku, marketplace_id=marketplace_id)
        if not offer_id:
            logger.warning(
                "eBay reported an existing offer for %s but the lookup returned none", sku
            )
            return ""
        offers.update_offer(client, offer_id, payload)
    except EbayError as exc:
        logger.warning("Could not reuse the existing offer for %s: %s", sku, exc)
        return ""
    logger.info("Reused the existing eBay offer %s for %s after a 25002", offer_id, sku)
    return offer_id


def _store_offer(
    db: Session,
    product: Product,
    offer_id: str,
    *,
    item: PublishItem,
    settings: Settings,
    raw: dict[str, Any] | None = None,
) -> None:
    """Write the offerId to the item, the product and ``product_listings`` — then flush.

    The flush is the point of this helper: eBay keeps the offer even when ``bulkPublishOffer``
    fails, so the id has to be persisted *before* the publish stage runs. Without it a retry
    asks eBay to create a second offer for the same SKU and gets error ``25002`` back.
    """
    item.offer_id = offer_id
    item.stage = PublishStage.OFFER
    item.status = PublishItemStatus.SUCCESS
    item.ebay_http_status = 200
    item.ebay_errors = None
    product.ebay_offer_id = offer_id
    product.ebay_marketplace_id = settings.ebay_marketplace_id
    _upsert_listing(
        db,
        product,
        offer_id=offer_id,
        marketplace=settings.ebay_marketplace_id,
        offer_status=OfferStatus.CREATED,
        raw=raw,
    )
    db.flush()


def _stage_publish(
    db: Session,
    run: PublishRun,
    items: dict[int, PublishItem],
    offered: list[tuple[Product, str]],
    *,
    settings: Settings,
    client: EbayClient,
) -> list[PublishedItem]:
    """Stage ``PUBLISH``: publish the offers, flip the products, return what went live.

    The returned :class:`PublishedItem` list is the input to the non-fatal Promoted Listings
    stage: only listings that got a ``listingId`` can be advertised.
    """
    offer_ids = [offer_id for _product, offer_id in offered]
    responses = offers.bulk_publish_offer(client, offer_ids, chunk_size=run.chunk_size)
    results = index_results(responses)
    published: list[PublishedItem] = []

    for product, offer_id in offered:
        item = items[product.id]
        result = results.get(offer_id)
        _record_result(item, result, PublishStage.PUBLISH)
        listing_id = (result.listing_id or "").strip() if result is not None else ""
        if result is None or not result.ok:
            _mark_publish_failed(db, product)
            continue
        if not listing_id:
            _mark_publish_failed(db, product)
            _fail_item(
                item,
                PublishStage.PUBLISH,
                http_status=result.status_code,
                code=ERROR_MISSING_LISTING_ID,
                message="eBay published the offer but returned no listingId.",
            )
            continue

        published_at = utcnow()
        item.listing_id = listing_id
        item.stage = PublishStage.DONE
        item.finished_at = published_at
        product.ebay_listing_id = listing_id
        product.ebay_marketplace_id = settings.ebay_marketplace_id
        product.published_at = published_at
        _upsert_listing(
            db,
            product,
            offer_id=offer_id,
            marketplace=settings.ebay_marketplace_id,
            offer_status=OfferStatus.PUBLISHED,
            listing_id=listing_id,
            listed_at=published_at,
            raw=dict(result.raw),
        )
        approval_service.record_status(
            db,
            product,
            ProductStatus.PUBLISHED,
            reason=f"Published to eBay as listing {listing_id}",
            actor=StatusActor.SYSTEM,
        )
        published.append(PublishedItem(product=product, offer_id=offer_id, listing_id=listing_id))
    return published


def _dry_run_ad_summary(
    db: Session,
    products: Sequence[Product],
    settings: Settings,
    *,
    client: EbayClient | None = None,
) -> dict[str, Any] | None:
    """What the ad stage *would* do, recorded on a dry run without spending a call.

    A dry run never publishes, so the products have no ``ebay_listing_id`` yet: the count is
    taken from the resolved rates (the same rule :func:`planned_ad_calls` uses), not from a
    live listing.
    """
    defaults = pricing.margin_defaults(db)
    promotable = sum(
        1
        for product in products
        if pricing.effective_ad_rate_pct(product.ad_rate_pct, defaults["ad_rate_percent"])
        is not None
    )
    if not promotable:
        return None
    reason = ad_guardrail(db, settings, client)
    if reason is not None:
        return {"status": "SKIPPED", "reason": reason, "planned": promotable, "promoted": 0}
    return {"status": "DRY_RUN", "planned": promotable, "promoted": 0}


def _stage_adverts(
    db: Session,
    run: PublishRun,
    published: list[PublishedItem],
    *,
    settings: Settings,
    client: EbayClient,
) -> None:
    """Post-publish Promoted Listings stage — **never fatal to the run**.

    The listings are already live at this point, so no failure here may fail the run or any
    item: every outcome — a guardrail skip, a per-SKU rejection, an unexpected error — is
    written to ``publish_runs.ad_summary`` and the run finishes as though publishing succeeded.
    Only listings with a resolved 2%+ rate are sent; each chunk is one metered
    ``bulk_create_ads_by_inventory_reference`` call, which is exactly what the estimate counted.
    """
    try:
        products = [item.product for item in published]
        plan = marketing.plan_ads(products, defaults=pricing.margin_defaults(db))
        if not plan.ads:
            return
        reason = ad_guardrail(db, settings, client)
        if reason is not None:
            run.ad_summary = {
                "status": "SKIPPED",
                "reason": reason,
                "planned": len(plan.ads),
                "promoted": 0,
            }
            return
        document = marketing.promoted_listings(db)
        campaign_id = marketing.campaign_id_for(document, settings.ebay_marketplace_id)
        by_product = {item.product.id: item for item in published}
        responses = marketing.create_ads(
            client, campaign_id, plan.ads, chunk_size=run.chunk_size
        )
        results = index_results(responses)
        promoted: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for target in plan.ads:
            result = results.get(target.sku_code)
            if result is not None and result.ok:
                ad_id = (result.ad_id or "").strip() or None
                listed = by_product.get(target.product_id)
                listing = (
                    db.scalar(
                        select(ProductListing).where(
                            ProductListing.marketplace_id == settings.ebay_marketplace_id,
                            ProductListing.ebay_offer_id == listed.offer_id,
                        )
                    )
                    if listed is not None
                    else None
                )
                if listing is not None:
                    listing.ad_id = ad_id or listing.ad_id
                    listing.ad_rate_pct = target.rate_pct
                    listing.ad_status = AdStatus.ACTIVE
                    listing.updated_at = utcnow()
                promoted.append(
                    {
                        "product_id": target.product_id,
                        "sku_code": target.sku_code,
                        "ad_id": ad_id,
                        "ad_rate_pct": target.rate_pct,
                    }
                )
            else:
                errors = [dict(error) for error in (result.errors if result else ())]
                failed.append(
                    {
                        "product_id": target.product_id,
                        "sku_code": target.sku_code,
                        "errors": errors,
                    }
                )
        if not promoted and failed:
            status = "FAILED"
        elif failed:
            status = "PARTIAL"
        else:
            status = "COMPLETED"
        run.ad_summary = {
            "status": status,
            "campaign_id": campaign_id,
            "planned": len(plan.ads),
            "promoted": len(promoted),
            "failed": len(failed),
            "results": promoted + failed,
            "skipped": [
                {"product_id": skip.product_id, "sku_code": skip.sku_code, "code": skip.code}
                for skip in plan.skipped
                if skip.code != marketing.CODE_NO_RATE
            ],
        }
        logger.info(
            "Publish run %s Promoted Listings stage: %s (%s promoted, %s failed)",
            run.id,
            status,
            len(promoted),
            len(failed),
        )
    except MarketingScopeMissingError as exc:
        logger.warning("Publish run %s: Promoted Listings skipped — %s", run.id, exc.message)
        run.ad_summary = {"status": "SKIPPED", "reason": marketing.REASON_SCOPE_MISSING}
    except Exception as exc:  # noqa: BLE001 - ads are never allowed to fail a publish run
        logger.warning("Publish run %s: Promoted Listings stage failed: %s", run.id, exc)
        run.ad_summary = {"status": "ERROR", "message": str(exc)[:300]}


# --------------------------------------------------------------------------- #
# Ledger helpers
# --------------------------------------------------------------------------- #
def index_results(responses: list[Any]) -> dict[str, BulkItemResult]:
    """Flatten chunk responses into ``{key: result}`` (SKU or offerId, whichever was sent)."""
    indexed: dict[str, BulkItemResult] = {}
    for response in responses:
        for key, result in zip(response.keys, response.results, strict=False):
            if key:
                indexed[key] = result
    return indexed


def _record_result(item: PublishItem, result: BulkItemResult | None, stage: PublishStage) -> None:
    """Copy eBay's per-item verdict onto the ledger row."""
    item.stage = stage
    if result is None:
        item.status = PublishItemStatus.FAILED
        item.ebay_http_status = None
        item.ebay_errors = [
            {
                "code": "MISSING_ITEM_RESPONSE",
                "message": "eBay did not return a result for this product.",
            }
        ]
        item.finished_at = utcnow()
        return
    item.ebay_http_status = result.status_code
    item.ebay_errors = [dict(error) for error in result.errors] or None
    item.status = PublishItemStatus.SUCCESS if result.ok else PublishItemStatus.FAILED
    if not result.ok:
        item.finished_at = utcnow()


def _fail_item(
    item: PublishItem,
    stage: PublishStage,
    *,
    http_status: int | None,
    code: str,
    message: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Record a local (non-eBay) failure in the same shape as an eBay one."""
    error: dict[str, Any] = {"code": code, "message": message}
    if extra:
        error["details"] = extra
    item.stage = stage
    item.status = PublishItemStatus.FAILED
    item.ebay_http_status = http_status
    item.ebay_errors = [error]
    item.finished_at = utcnow()


def _mark_publish_failed(db: Session, product: Product) -> None:
    """Move a product to ``PUBLISH_FAILED`` with an audit row (idempotent)."""
    if product.status is ProductStatus.PUBLISH_FAILED:
        return
    approval_service.record_status(
        db,
        product,
        ProductStatus.PUBLISH_FAILED,
        reason="A publish stage failed; see the run's item errors",
        actor=StatusActor.SYSTEM,
    )


def _upsert_listing(
    db: Session,
    product: Product,
    *,
    offer_id: str,
    marketplace: str,
    offer_status: OfferStatus,
    listing_id: str | None = None,
    listed_at: datetime | None = None,
    raw: dict[str, Any] | None = None,
) -> ProductListing:
    """Keep ``product_listings`` in step with the eBay identifiers (Phase 2's feed)."""
    listing = db.scalar(
        select(ProductListing).where(
            ProductListing.marketplace_id == marketplace,
            ProductListing.ebay_offer_id == offer_id,
        )
    )
    if listing is None:
        listing = ProductListing(
            product_id=product.id,
            marketplace_id=marketplace,
            ebay_offer_id=offer_id,
        )
        db.add(listing)
        # Sessions run with autoflush=False, so flush before the next lookup in this run.
        db.flush()
    listing.ebay_listing_id = listing_id or listing.ebay_listing_id
    listing.offer_status = offer_status
    listing.quantity = max(1, int(product.quantity or 1))
    listing.price_cents = product.price_cents
    listing.currency = product.currency
    if listed_at is not None:
        listing.listed_at = listed_at
    if raw is not None:
        listing.raw = raw
    if offer_status is OfferStatus.PUBLISHED:
        _clear_ended_state(product, listing)
    return listing


def _clear_ended_state(product: Product, listing: ProductListing) -> None:
    """A republished listing is live again: drop the signs of its previous life (0 calls).

    A relist **reuses** the offer id, so it reuses the same ledger row: ``ended_at`` on the
    product and the listing, the "missing on eBay" stamp and the Seller Hub drift snapshot all
    describe the listing that just ended. Leaving them set would make a live listing look ended
    and drifted at once (and keep the inventory row out of its age/drift filters).
    """
    product.ended_at = None
    listing.ended_at = None
    listing.missing_on_ebay_at = None
    listing.drift_fields = None
    listing.drift_detected_at = None


def _finish_run(
    db: Session,
    run: PublishRun,
    *,
    api_calls: int | None = None,
    failure: str | None = None,
) -> PublishRun:
    """Close the run: outcome, call ledger and the ``estimated == actual`` check."""
    items = list(run.items)
    failed = sum(1 for item in items if item.status is PublishItemStatus.FAILED)
    skipped = sum(1 for item in items if item.status is PublishItemStatus.SKIPPED)

    problems: list[str] = []
    if failure:
        run.status = PublishRunStatus.FAILED
        problems.append(failure)
    elif failed:
        run.status = PublishRunStatus.COMPLETED_WITH_ERRORS
        problems.append(f"{failed} of {len(items)} item(s) failed.")
    else:
        run.status = PublishRunStatus.COMPLETED

    if api_calls is not None:
        run.actual_ebay_calls = max(int(api_calls), 0)
        if run.actual_ebay_calls != run.estimated_ebay_calls:
            mismatch = (
                "Call ledger mismatch: estimated "
                f"{run.estimated_ebay_calls}, actual {run.actual_ebay_calls}."
            )
            logger.warning("Publish run %s: %s", run.id, mismatch)
            problems.append(mismatch)

    run.error_summary = " ".join(problems) or None
    run.finished_at = utcnow()
    db.flush()
    logger.info(
        "Publish run %s finished: %s (%s items, %s skipped, %s eBay calls)",
        run.id,
        run.status.value,
        len(items) - skipped,
        skipped,
        run.actual_ebay_calls,
    )
    return run


# --------------------------------------------------------------------------- #
# Queries & retries
# --------------------------------------------------------------------------- #
def get_run(db: Session, run_id: int) -> PublishRun:
    """One run with its items (``404`` when it does not exist)."""
    run = db.get(PublishRun, int(run_id))
    if run is None:
        raise NotFoundError(f"Publish run {run_id} does not exist.", details={"run_id": run_id})
    return run


def list_runs(db: Session, *, page: int = 1, page_size: int = 20) -> tuple[list[PublishRun], int]:
    """Newest-first run history plus the total count (the Publish page's table)."""
    from sqlalchemy import func

    total = int(db.scalar(select(func.count()).select_from(PublishRun)) or 0)
    window = max(1, min(int(page_size or 20), listing_service.MAX_PAGE_SIZE))
    offset = (max(1, int(page or 1)) - 1) * window
    runs = list(
        db.scalars(
            select(PublishRun)
            .order_by(PublishRun.created_at.desc(), PublishRun.id.desc())
            .limit(window)
            .offset(offset)
        )
    )
    return runs, total


def list_items(db: Session, run_id: int) -> list[PublishItem]:
    """Per-product ledger rows for one run, in run order."""
    get_run(db, run_id)
    return list(
        db.scalars(
            select(PublishItem).where(PublishItem.run_id == int(run_id)).order_by(PublishItem.id)
        )
    )


def plan_retry_run(
    db: Session,
    run_id: int,
    *,
    dry_run: bool = False,
    settings: Settings | None = None,
    client: EbayClient | None = None,
) -> PublishRun:
    """Plan a new run covering only the products that failed in ``run_id`` (no eBay calls).

    Split from :func:`retry_failed_run` so the API can answer ``202`` + a run id and execute in
    the background: planning *and* executing here would run the retry twice (once inline, once
    in the background task the route queues), and the second pass — with nothing left pending —
    would overwrite the ledger of the first.
    """
    previous = get_run(db, run_id)
    failed_ids = [
        item.product_id
        for item in list_items(db, run_id)
        if item.status is PublishItemStatus.FAILED
    ]
    if not failed_ids:
        raise ConflictError(
            f"Publish run {previous.id} has no failed items to retry.",
            code="NO_FAILED_ITEMS",
            details={"run_id": previous.id},
        )
    logger.info("Retrying %s failed item(s) from run %s", len(failed_ids), previous.id)
    return plan_run(
        db,
        product_ids=failed_ids,
        dry_run=dry_run,
        trigger="RETRY",
        settings=settings,
        client=client,
    )


def retry_failed_run(
    db: Session,
    run_id: int,
    *,
    dry_run: bool = False,
    settings: Settings | None = None,
    storage: ObjectStorage | None = None,
    client: EbayClient | None = None,
) -> PublishRun:
    """Plan **and** execute a retry run in the caller's session (tests, scripts)."""
    run = plan_retry_run(db, run_id, dry_run=dry_run, settings=settings, client=client)
    return execute_run_in_session(db, run, settings=settings, storage=storage, client=client)


def publish_product(
    db: Session,
    product_id: int,
    *,
    dry_run: bool = False,
    settings: Settings | None = None,
    storage: ObjectStorage | None = None,
    client: EbayClient | None = None,
) -> PublishRun:
    """Plan **and** execute one product immediately (synchronous, for scripts/tests)."""
    run = plan_product_run(db, product_id, dry_run=dry_run, settings=settings, client=client)
    return execute_run_in_session(db, run, settings=settings, storage=storage, client=client)


def plan_product_run(
    db: Session,
    product_id: int,
    *,
    dry_run: bool = False,
    settings: Settings | None = None,
    client: EbayClient | None = None,
) -> PublishRun:
    """Plan a single-product run; still batched internally, so the ledger is identical."""
    product = listing_service.get_product(db, product_id)
    if product.status not in PUBLISHABLE_STATUSES:
        raise ConflictError(
            f"Product {product.id} is {product.status.value}; approve it before publishing.",
            code="INVALID_STATUS_TRANSITION",
            details={
                "product_id": product.id,
                "status": product.status.value,
                "expected": "APPROVED",
            },
        )
    return plan_run(
        db, product_ids=[product.id], dry_run=dry_run, settings=settings, client=client
    )


__all__ = [
    "ERROR_APPROVAL_FAILED",
    "ERROR_IMAGE_UPLOAD",
    "ERROR_MAPPING",
    "ERROR_MISSING_LISTING_ID",
    "ERROR_MISSING_OFFER_ID",
    "ERROR_NO_IMAGES",
    "ERROR_OFFER_UPDATE",
    "ERROR_POLICIES",
    "PUBLISHABLE_STATUSES",
    "TERMINAL_RUN_STATUSES",
    "PublishEstimate",
    "PublishSelection",
    "PublishedItem",
    "ad_guardrail",
    "estimate_publish",
    "execute_run",
    "execute_run_in_session",
    "get_run",
    "index_results",
    "list_items",
    "list_runs",
    "listing_photos",
    "pending_image_count",
    "plan_product_run",
    "planned_ad_calls",
    "plan_retry_run",
    "plan_run",
    "publish_product",
    "retry_failed_run",
    "run_publish",
    "select_products",
]
