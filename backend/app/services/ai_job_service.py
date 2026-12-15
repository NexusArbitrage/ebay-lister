"""Bulk generation jobs — the bookkeeping around ``POST /api/v1/ai/jobs``.

A job is *not* a database table on purpose. It is a short-lived progress record around N
:func:`app.services.ai_service.generate_for_product` calls, and the durable record of what
happened already exists: one ``ai_generations`` row per product. Keeping the job in memory
means no migration, no cleanup task and no second source of truth — the trade-off is that a
restart forgets the job list (the generations themselves survive).

Each product runs in its own session and its own try/except, so one bad photo set never
rolls back the products that already succeeded (PLAN D12's spirit, applied to AI calls).
"""

from __future__ import annotations

import enum
import threading
from dataclasses import dataclass, field
from datetime import datetime
from uuid import uuid4

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import AppError, NotFoundError, ValidationAppError
from app.core.logging import get_logger
from app.core.paths import DataPaths
from app.db.base import session_scope, utcnow
from app.db.enums import AiTrigger, ProductStatus
from app.services import ai_service
from app.services.ebay.client import EbayClient
from app.services.vision import VisionProvider

logger = get_logger("ai.jobs")

#: Finished jobs kept for polling; the registry is a UI convenience, not history.
MAX_RETAINED_JOBS = 50

#: A job may only regenerate DRAFT products: approved or published copy belongs to the owner
#: (and live listings to eBay), and ``apply_result`` would otherwise overwrite it.
ERROR_INVALID_STATUS = "INVALID_STATUS"


class AiJobStatus(enum.StrEnum):
    """Lifecycle of one bulk job (matches the plan's ``pending/running/done/failed``)."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    DONE = "DONE"
    FAILED = "FAILED"


class AiJobItemStatus(enum.StrEnum):
    """Per-product outcome inside a job."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    CACHED = "CACHED"
    ERROR = "ERROR"


@dataclass
class AiJobItem:
    product_id: int
    status: AiJobItemStatus = AiJobItemStatus.PENDING
    generation_id: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    #: Provider calls this item spent (vision call + any text-only aspect-fill call).
    provider_calls: int = 0


@dataclass
class AiJob:
    """One batch request and its progress."""

    id: str
    items: list[AiJobItem]
    force: bool = False
    status: AiJobStatus = AiJobStatus.PENDING
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime = field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @property
    def product_ids(self) -> list[int]:
        return [item.product_id for item in self.items]

    @property
    def completed(self) -> int:
        """Products that reached a terminal state (success, cache hit or error)."""
        return sum(
            1
            for item in self.items
            if item.status
            in (AiJobItemStatus.SUCCESS, AiJobItemStatus.CACHED, AiJobItemStatus.ERROR)
        )

    @property
    def succeeded(self) -> int:
        return sum(
            1
            for item in self.items
            if item.status in (AiJobItemStatus.SUCCESS, AiJobItemStatus.CACHED)
        )

    @property
    def failed(self) -> int:
        return sum(1 for item in self.items if item.status is AiJobItemStatus.ERROR)

    @property
    def provider_calls(self) -> int:
        """Model calls actually spent (cache hits cost nothing; aux fills count)."""
        return sum(item.provider_calls for item in self.items)


_REGISTRY: dict[str, AiJob] = {}
_REGISTRY_LOCK = threading.Lock()

#: Only one bulk job writes at a time: SQLite has a single writer and the vision budget is
#: global, so serialising jobs is both simpler and fairer than interleaving them.
_RUN_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
def create_job(db: Session, product_ids: list[int], *, force: bool = False) -> AiJob:
    """Validate a batch request and register it (starting it is the caller's job)."""
    unique_ids = list(dict.fromkeys(product_ids))
    if not unique_ids:
        raise ValidationAppError("Send at least one product id.", code="NO_PRODUCTS_SELECTED")
    if len(unique_ids) > ai_service.MAX_JOB_PRODUCTS:
        raise ValidationAppError(
            f"A job may cover at most {ai_service.MAX_JOB_PRODUCTS} products.",
            code="TOO_MANY_PRODUCTS",
            details={"limit": ai_service.MAX_JOB_PRODUCTS, "requested": len(unique_ids)},
        )

    missing: list[int] = []
    for product_id in unique_ids:
        try:
            ai_service.get_product(db, product_id)
        except NotFoundError:
            missing.append(product_id)
    if missing:
        raise NotFoundError(
            "Some products in the batch do not exist.",
            details={"missing_product_ids": missing},
        )

    job = AiJob(
        id=uuid4().hex[:12],
        items=[AiJobItem(product_id=product_id) for product_id in unique_ids],
        force=force,
    )
    with _REGISTRY_LOCK:
        _REGISTRY[job.id] = job
        _prune_locked()
    logger.info("Registered AI job %s for %s products", job.id, len(unique_ids))
    return job


def get_job(job_id: str) -> AiJob:
    with _REGISTRY_LOCK:
        job = _REGISTRY.get(job_id)
    if job is None:
        raise NotFoundError(
            f"AI job {job_id} does not exist (jobs live in-process and reset on restart).",
            details={"job_id": job_id},
        )
    return job


def list_jobs() -> list[AiJob]:
    """Newest first — the UI's job tray."""
    with _REGISTRY_LOCK:
        return sorted(_REGISTRY.values(), key=lambda job: job.created_at, reverse=True)


def reset_jobs() -> None:
    """Drop every job (tests; also called on shutdown)."""
    with _REGISTRY_LOCK:
        _REGISTRY.clear()


def _prune_locked() -> None:
    """Keep the registry bounded by discarding the oldest finished jobs."""
    if len(_REGISTRY) <= MAX_RETAINED_JOBS:
        return
    finished = sorted(
        (job for job in _REGISTRY.values() if job.finished_at is not None),
        key=lambda job: job.finished_at or job.created_at,
    )
    for job in finished[: len(_REGISTRY) - MAX_RETAINED_JOBS]:
        _REGISTRY.pop(job.id, None)


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #
def run_job(
    job_id: str,
    *,
    settings: Settings | None = None,
    paths: DataPaths | None = None,
    provider: VisionProvider | None = None,
    ebay_client: EbayClient | None = None,
) -> AiJob:
    """Generate every product in the job, one session per product.

    Safe to call from a background task: it opens its own sessions and never raises for a
    per-product failure — the failure is recorded on the item and the job continues.

    ``ebay_client`` is optional: when omitted, each product's grounding pass builds/reuses the
    shared client only if eBay credentials are configured (tests pass a fake transport client).
    """
    job = get_job(job_id)
    with _RUN_LOCK:
        job.status = AiJobStatus.RUNNING
        job.started_at = utcnow()
        for item in job.items:
            if not _run_item(
                job,
                item,
                settings=settings,
                paths=paths,
                provider=provider,
                ebay_client=ebay_client,
            ):
                break
        job.finished_at = utcnow()
        if job.status is AiJobStatus.RUNNING:
            job.status = AiJobStatus.DONE if job.failed < len(job.items) else AiJobStatus.FAILED
        logger.info(
            "AI job %s finished: %s ok, %s failed, %s calls",
            job.id,
            job.succeeded,
            job.failed,
            job.provider_calls,
        )
    return job


def _run_item(
    job: AiJob,
    item: AiJobItem,
    *,
    settings: Settings | None,
    paths: DataPaths | None,
    provider: VisionProvider | None,
    ebay_client: EbayClient | None = None,
) -> bool:
    """Generate one product. Returns ``False`` when the whole job must stop."""
    item.status = AiJobItemStatus.RUNNING
    try:
        with session_scope() as db:
            product = ai_service.get_product(db, item.product_id)
            if product.status is not ProductStatus.DRAFT:
                item.status = AiJobItemStatus.ERROR
                item.error_code = ERROR_INVALID_STATUS
                item.error_message = (
                    f"Only DRAFT products can be generated (status is {product.status.value})."
                )
                logger.info(
                    "AI job %s: product %s rejected (%s is %s)",
                    job.id,
                    item.product_id,
                    ERROR_INVALID_STATUS,
                    product.status.value,
                )
                return True
            outcome = ai_service.generate_for_product(
                db,
                product,
                force=job.force,
                provider=provider,
                settings=settings,
                paths=paths,
                trigger=AiTrigger.BULK,
                ebay_client=ebay_client,
            )
    except ai_service.AiBudgetExceededError as exc:
        item.status = AiJobItemStatus.ERROR
        item.error_code = exc.code
        item.error_message = exc.message
        job.status = AiJobStatus.FAILED
        job.error_code = exc.code
        job.error_message = exc.message
        logger.warning("AI job %s stopped: %s", job.id, exc.message)
        return False
    except AppError as exc:
        item.status = AiJobItemStatus.ERROR
        item.error_code = exc.code
        item.error_message = exc.message
        logger.info("AI job %s: product %s rejected (%s)", job.id, item.product_id, exc.code)
        return True
    except Exception as exc:  # noqa: BLE001 - a job must survive one unexpected product
        item.status = AiJobItemStatus.ERROR
        item.error_code = "INTERNAL_ERROR"
        item.error_message = str(exc)[:500]
        logger.exception("AI job %s: product %s crashed", job.id, item.product_id)
        return True

    item.generation_id = outcome.generation.id
    item.provider_calls = outcome.provider_calls
    if outcome.succeeded:
        item.status = AiJobItemStatus.CACHED if outcome.cached else AiJobItemStatus.SUCCESS
    else:
        item.status = AiJobItemStatus.ERROR
        item.error_code = outcome.generation.error_code
        item.error_message = outcome.generation.error_message
    return True


__all__ = [
    "ERROR_INVALID_STATUS",
    "MAX_RETAINED_JOBS",
    "AiJob",
    "AiJobItem",
    "AiJobItemStatus",
    "AiJobStatus",
    "create_job",
    "get_job",
    "list_jobs",
    "reset_jobs",
    "run_job",
]
