"""Publish endpoints — Module 5 (PLAN.md §4.6).

Every route here is a thin wrapper over :mod:`app.services.ebay.publisher`; the interesting
work (chunking, metering, per-item ledger) lives in the service so a background thread and a
test exercise exactly the same code.

``POST /publish/run`` answers **202** with the freshly planned run and executes it in a
background task (PLAN.md §4: "long operations return 202 + a run id; the frontend polls the
run resource"). ``wait=true`` blocks instead — that is what the single-product path, scripts
and the tests use when they want the finished ledger in one response.
"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Query, status

from app.api.deps import DbSession, EbayClientDep, SettingsDep, StorageDep
from app.core.config import Settings
from app.db.enums import PublishItemStatus
from app.models.publish import PublishRun
from app.schemas.publish import (
    PublishEstimateRequest,
    PublishEstimateResponse,
    PublishItemRead,
    PublishRunCounts,
    PublishRunDetail,
    PublishRunPage,
    PublishRunRead,
    PublishRunRequest,
    SkippedProduct,
)
from app.services import listing_service
from app.services.ebay import publisher
from app.services.ebay.client import EbayClient
from app.services.storage import ObjectStorage

router = APIRouter(tags=["publish"])


def _counts(run: PublishRun) -> PublishRunCounts:
    items = list(run.items)
    return PublishRunCounts(
        total=len(items),
        succeeded=sum(1 for item in items if item.status is PublishItemStatus.SUCCESS),
        failed=sum(1 for item in items if item.status is PublishItemStatus.FAILED),
        skipped=sum(1 for item in items if item.status is PublishItemStatus.SKIPPED),
        pending=sum(1 for item in items if item.status is PublishItemStatus.PENDING),
    )


def _detail(run: PublishRun) -> PublishRunDetail:
    detail = PublishRunDetail.model_validate(run)
    detail.counts = _counts(run)
    detail.items = [PublishItemRead.from_item(item) for item in run.items]
    return detail


def _execute(run_id: int, settings: Settings, storage: ObjectStorage, client: EbayClient) -> None:
    """Background entry point: executes the run in its own session.

    The request's storage backend and eBay client are handed over on purpose: the run then
    shares the process-wide connection pool and OAuth token, and tests get the same injected
    fakes the route used.
    """
    publisher.execute_run(run_id, settings=settings, storage=storage, client=client)


@router.post(
    "/publish/estimate",
    response_model=PublishEstimateResponse,
    summary="Preview the R2 uploads and eBay calls a run would cost",
)
def estimate(
    payload: PublishEstimateRequest,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
) -> PublishEstimateResponse:
    """Local arithmetic only: ``3 × ⌈N/25⌉`` eBay calls plus one R2 PUT per uncached photo.

    When a Promoted Listings campaign is linked and auto-advertise is on, the post-publish ad
    chunks are counted too (``ad_calls``); reading ``client.auth.has_marketing_scope`` never
    spends a call.
    """
    result = publisher.estimate_publish(
        db,
        product_ids=payload.product_ids,
        all_approved=payload.all_approved,
        settings=settings,
        client=client,
    )
    return PublishEstimateResponse(
        items=result.items,
        image_uploads=result.image_uploads,
        inventory_calls=result.inventory_calls,
        offer_calls=result.offer_calls,
        publish_calls=result.publish_calls,
        ad_calls=result.ad_calls,
        total_ebay_calls=result.total_ebay_calls,
        chunk_size=result.chunk_size,
        product_ids=result.product_ids,
        skipped=[SkippedProduct(**row) for row in result.skipped],
    )


@router.post(
    "/publish/run",
    response_model=PublishRunDetail,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start a publish run (dry or live)",
    responses={
        422: {"description": "Nothing to publish, or policies are unresolved"},
    },
)
def start_run(
    payload: PublishRunRequest,
    db: DbSession,
    settings: SettingsDep,
    storage: StorageDep,
    client: EbayClientDep,
    background: BackgroundTasks,
) -> PublishRunDetail:
    """Plan the run (ledger row + items) and hand the work to a background task."""
    run = publisher.plan_run(
        db,
        product_ids=payload.product_ids,
        all_approved=payload.all_approved,
        dry_run=payload.dry_run,
        trigger=payload.trigger,
        settings=settings,
        client=client,
    )
    db.commit()
    run_id = run.id

    if payload.wait:
        publisher.execute_run(run_id, settings=settings, storage=storage, client=client)
        db.expire_all()
        return _detail(publisher.get_run(db, run_id))

    background.add_task(_execute, run_id, settings, storage, client)
    db.expire_all()
    return _detail(publisher.get_run(db, run_id))


@router.get("/publish/runs", response_model=PublishRunPage, summary="Publish run history")
def list_runs(
    db: DbSession,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=listing_service.MAX_PAGE_SIZE),
) -> PublishRunPage:
    """Newest first, with per-status counts so the table can colour a row."""
    runs, total = publisher.list_runs(db, page=page, page_size=page_size)
    return PublishRunPage(
        items=[PublishRunRead.from_run(run, counts=_counts(run)) for run in runs],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/publish/runs/{run_id}",
    response_model=PublishRunDetail,
    summary="One run with its per-item ledger",
)
def get_run(run_id: int, db: DbSession) -> PublishRunDetail:
    return _detail(publisher.get_run(db, run_id))


@router.get(
    "/publish/runs/{run_id}/items",
    response_model=list[PublishItemRead],
    summary="Per-product stage results and eBay error bodies",
)
def list_run_items(run_id: int, db: DbSession) -> list[PublishItemRead]:
    return [PublishItemRead.from_item(item) for item in publisher.list_items(db, run_id)]


@router.post(
    "/publish/runs/{run_id}/retry-failed",
    response_model=PublishRunDetail,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Re-run only the products that failed",
    responses={409: {"description": "That run has no failed items"}},
)
def retry_failed(
    run_id: int,
    db: DbSession,
    settings: SettingsDep,
    storage: StorageDep,
    client: EbayClientDep,
    background: BackgroundTasks,
    payload: PublishRunRequest | None = None,
) -> PublishRunDetail:
    """A brand-new run covering just the ``FAILED`` items of ``run_id``.

    Only *planned* here: the route hands the new run id to the background task (or blocks when
    ``wait`` is set). Planning and executing in one call would publish the retry twice and let
    the second, empty pass overwrite the ledger of the first.
    """
    dry_run = bool(payload and payload.dry_run)
    wait = bool(payload and payload.wait)
    new_run = publisher.plan_retry_run(
        db, run_id, dry_run=dry_run, settings=settings, client=client
    )
    db.commit()
    new_run_id = new_run.id

    if wait:
        publisher.execute_run(new_run_id, settings=settings, storage=storage, client=client)
        db.expire_all()
        return _detail(publisher.get_run(db, new_run_id))

    background.add_task(_execute, new_run_id, settings, storage, client)
    db.expire_all()
    return _detail(publisher.get_run(db, new_run_id))


@router.post(
    "/products/{product_id}/publish",
    response_model=PublishRunDetail,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Publish one product (still batched internally)",
    responses={409: {"description": "The product is not approved"}},
)
def publish_one(
    product_id: int,
    db: DbSession,
    settings: SettingsDep,
    storage: StorageDep,
    client: EbayClientDep,
    background: BackgroundTasks,
    dry_run: bool = Query(False, description="Validate and simulate without any eBay call"),
    wait: bool = Query(False, description="Block until the run finishes"),
) -> PublishRunDetail:
    """Single-item convenience path; the ledger row is identical to a batch run's."""
    run = publisher.plan_product_run(
        db, product_id, dry_run=dry_run, settings=settings, client=client
    )
    db.commit()
    run_id = run.id

    if wait:
        publisher.execute_run(run_id, settings=settings, storage=storage, client=client)
        db.expire_all()
        return _detail(publisher.get_run(db, run_id))

    background.add_task(_execute, run_id, settings, storage, client)
    db.expire_all()
    return _detail(publisher.get_run(db, run_id))


__all__ = ["router"]
