"""Batch actions on products selected in the review queue (0 eBay calls).

Three operations live here, all driven by the review page's sticky batch bar:

* :func:`assign_postage_preset` — set (or clear with ``None``) ``products.postage_preset`` on
  many items. Local data only: no status change, no audit row, no eBay call. Items whose own
  fulfillment policy is pinned are skipped (clearing the pin is an explicit single-item edit),
  as are items on a locked status (live, sold, ended or archived).
* :func:`assign_ad_rate` — set (or clear with ``None``) ``products.ad_rate_pct`` on many items.
  Local data too: changing the rate of a live listing changes only what the *next* Apply ad
  sends; nothing reaches eBay until the counted Apply action.
* :func:`approve_products` — wrap :func:`approval_service.approve_product` per item so a draft
  that fails validation is isolated: it comes back as ``FAILED`` with the same ``fields`` map
  the single-item approve endpoint returns, and the rest of the selection still approves.

No function ever fails a whole request because of one product: every named id gets a row in
the returned :class:`BatchOutcome` (``SUCCEEDED`` / ``SKIPPED`` / ``FAILED`` with a code and a
message). The caller commits once after the loop, mirroring :mod:`app.services.bin_service`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import AppError, ValidationAppError
from app.db.base import utcnow
from app.db.enums import ProductStatus
from app.models.product import Product
from app.schemas.product import BatchItemResult, BatchOutcomeStatus
from app.services import approval_service, pricing
from app.services.ebay import mapper

#: Statuses whose local listing fields a batch action may still edit.
EDITABLE_BATCH_STATUSES: Final = (
    ProductStatus.DRAFT,
    ProductStatus.APPROVED,
    ProductStatus.PUBLISH_FAILED,
)

#: Statuses frozen for batch edits (live, sold, ended or archived stock).
LOCKED_BATCH_STATUSES: Final = (
    ProductStatus.PUBLISHING,
    ProductStatus.PUBLISHED,
    ProductStatus.SOLD,
    ProductStatus.ENDED,
    ProductStatus.ARCHIVED,
)

#: Per-item outcome codes the UI groups on.
CODE_NOT_FOUND: Final = "NOT_FOUND"
CODE_STATUS_LOCKED: Final = "STATUS_LOCKED"
CODE_NOT_DRAFT: Final = "NOT_DRAFT"
CODE_POLICY_PINNED: Final = "POLICY_PINNED"
CODE_UNCHANGED: Final = "UNCHANGED"

MSG_NOT_FOUND: Final = "Product {product_id} does not exist."
MSG_STATUS_LOCKED: Final = "{status} products cannot be changed in a batch."
MSG_NOT_DRAFT: Final = "Only DRAFT products can be approved (status is {status})."
MSG_POLICY_PINNED: Final = (
    "This item pins its own fulfillment policy; clear the pin before assigning a preset."
)
MSG_UNCHANGED: Final = "Already uses this postage preset."
MSG_AD_RATE_UNCHANGED: Final = "Already uses this Promoted Listings ad rate."


@dataclass(frozen=True, slots=True)
class BatchOutcome:
    """The per-product ledger of one batch action."""

    action: str
    results: tuple[BatchItemResult, ...]

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def succeeded(self) -> int:
        return sum(1 for row in self.results if row.outcome == "SUCCEEDED")

    @property
    def skipped(self) -> int:
        return sum(1 for row in self.results if row.outcome == "SKIPPED")

    @property
    def failed(self) -> int:
        return sum(1 for row in self.results if row.outcome == "FAILED")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _wanted_ids(product_ids: Sequence[int]) -> tuple[int, ...]:
    """De-duplicate while keeping the order the caller named."""
    return tuple(dict.fromkeys(int(product_id) for product_id in product_ids))


def _load_products(db: Session, wanted: Sequence[int]) -> dict[int, Product]:
    if not wanted:
        return {}
    rows = db.scalars(select(Product).where(Product.id.in_(wanted)))
    return {product.id: product for product in rows}


def _row(
    product_id: int,
    sku_code: str | None,
    outcome: BatchOutcomeStatus,
    code: str | None = None,
    message: str | None = None,
    *,
    fields: dict[str, str] | None = None,
) -> BatchItemResult:
    return BatchItemResult(
        product_id=product_id,
        sku_code=sku_code,
        outcome=outcome,
        code=code,
        message=message,
        fields=fields,
    )


def _missing(product_id: int) -> BatchItemResult:
    return _row(
        product_id,
        None,
        "FAILED",
        CODE_NOT_FOUND,
        MSG_NOT_FOUND.format(product_id=product_id),
    )


# --------------------------------------------------------------------------- #
# Batch postage preset
# --------------------------------------------------------------------------- #
def assign_postage_preset(
    db: Session, product_ids: Sequence[int], postage_preset: str | None
) -> BatchOutcome:
    """Set (or clear with ``None``) the parcel class on every listed product.

    An unknown preset is a request-level ``422`` (``POSTAGE_PRESET_UNKNOWN``) before anything
    changes. Per-product refusals — a locked status, a pinned fulfillment policy, or a parcel
    class the item already holds — are ``SKIPPED`` rows so the rest of the batch still applies.
    """
    preset = str(postage_preset or "").strip().lower() or None
    mapper.validate_postage_preset(db, preset)
    wanted = _wanted_ids(product_ids)
    by_id = _load_products(db, wanted)
    now = utcnow()
    results: list[BatchItemResult] = []
    changed = False
    for product_id in wanted:
        product = by_id.get(product_id)
        if product is None:
            results.append(_missing(product_id))
            continue
        if product.status not in EDITABLE_BATCH_STATUSES:
            results.append(
                _row(
                    product.id,
                    product.sku_code,
                    "SKIPPED",
                    CODE_STATUS_LOCKED,
                    MSG_STATUS_LOCKED.format(status=product.status.value),
                )
            )
            continue
        if (product.fulfillment_policy_id or "").strip():
            results.append(
                _row(
                    product.id,
                    product.sku_code,
                    "SKIPPED",
                    CODE_POLICY_PINNED,
                    MSG_POLICY_PINNED,
                )
            )
            continue
        if (product.postage_preset or "").strip().lower() == (preset or ""):
            results.append(
                _row(
                    product.id,
                    product.sku_code,
                    "SKIPPED",
                    CODE_UNCHANGED,
                    MSG_UNCHANGED,
                )
            )
            continue
        product.postage_preset = preset
        product.updated_at = now
        changed = True
        results.append(_row(product.id, product.sku_code, "SUCCEEDED"))
    if changed:
        db.flush()
    return BatchOutcome(action="POSTAGE_PRESET_ASSIGN", results=tuple(results))


# --------------------------------------------------------------------------- #
# Batch Promoted Listings ad rate
# --------------------------------------------------------------------------- #
def _same_ad_rate(current: float | None, wanted: float | None) -> bool:
    if current is None or wanted is None:
        return current is None and wanted is None
    return abs(float(current) - float(wanted)) < 1e-9


def assign_ad_rate(
    db: Session, product_ids: Sequence[int], ad_rate_pct: float | None
) -> BatchOutcome:
    """Set (or clear with ``None``) the Promoted Listings ad rate on every listed product.

    An invalid rate (below eBay's 2% minimum and not zero, above 100%, more than one decimal
    place) is a request-level ``422 AD_RATE_OUT_OF_RANGE`` before anything changes. Per-product
    refusals — a locked status or an item already holding the rate — are ``SKIPPED`` rows so the
    rest of the batch still applies. Local only: 0 eBay calls, no status change, no audit row.
    """
    error = pricing.ad_rate_pct_error(ad_rate_pct)
    if error is not None:
        raise ValidationAppError(
            "The Promoted Listings ad rate is out of range.",
            code=pricing.AD_RATE_OUT_OF_RANGE_CODE,
            details={"fields": {"ad_rate_pct": error}},
        )
    wanted = pricing.normalise_ad_rate_pct(ad_rate_pct)
    int_ids = _wanted_ids(product_ids)
    by_id = _load_products(db, int_ids)
    now = utcnow()
    results: list[BatchItemResult] = []
    changed = False
    for product_id in int_ids:
        product = by_id.get(product_id)
        if product is None:
            results.append(_missing(product_id))
            continue
        if product.status not in EDITABLE_BATCH_STATUSES:
            results.append(
                _row(
                    product.id,
                    product.sku_code,
                    "SKIPPED",
                    CODE_STATUS_LOCKED,
                    MSG_STATUS_LOCKED.format(status=product.status.value),
                )
            )
            continue
        if _same_ad_rate(product.ad_rate_pct, wanted):
            results.append(
                _row(
                    product.id,
                    product.sku_code,
                    "SKIPPED",
                    CODE_UNCHANGED,
                    MSG_AD_RATE_UNCHANGED,
                )
            )
            continue
        product.ad_rate_pct = wanted
        product.updated_at = now
        changed = True
        results.append(_row(product.id, product.sku_code, "SUCCEEDED"))
    if changed:
        db.flush()
    return BatchOutcome(action="AD_RATE_ASSIGN", results=tuple(results))


# --------------------------------------------------------------------------- #
# Batch approve
# --------------------------------------------------------------------------- #
def approve_products(db: Session, product_ids: Sequence[int]) -> BatchOutcome:
    """Validate and approve every ``DRAFT`` product in the list, one item at a time.

    ``approval_service.approve_product`` validates *before* it mutates, so a rejected draft
    leaves nothing behind and needs no savepoint. Only ``DRAFT`` products are attempted; any
    other status is ``SKIPPED`` with its current status in the message.
    """
    wanted = _wanted_ids(product_ids)
    by_id = _load_products(db, wanted)
    results: list[BatchItemResult] = []
    changed = False
    for product_id in wanted:
        product = by_id.get(product_id)
        if product is None:
            results.append(_missing(product_id))
            continue
        if product.status is not ProductStatus.DRAFT:
            results.append(
                _row(
                    product.id,
                    product.sku_code,
                    "SKIPPED",
                    CODE_NOT_DRAFT,
                    MSG_NOT_DRAFT.format(status=product.status.value),
                )
            )
            continue
        try:
            outcome = approval_service.approve_product(db, product.id)
        except AppError as exc:
            fields = exc.details.get("fields")
            results.append(
                _row(
                    product.id,
                    product.sku_code,
                    "FAILED",
                    exc.code,
                    exc.message,
                    fields=fields if isinstance(fields, dict) else None,
                )
            )
            continue
        changed = True
        results.append(_row(outcome.product.id, outcome.product.sku_code, "SUCCEEDED"))
    if changed:
        db.flush()
    return BatchOutcome(action="APPROVE", results=tuple(results))


__all__ = [
    "CODE_NOT_DRAFT",
    "CODE_NOT_FOUND",
    "CODE_POLICY_PINNED",
    "CODE_STATUS_LOCKED",
    "CODE_UNCHANGED",
    "EDITABLE_BATCH_STATUSES",
    "LOCKED_BATCH_STATUSES",
    "BatchOutcome",
    "approve_products",
    "assign_ad_rate",
    "assign_postage_preset",
]
