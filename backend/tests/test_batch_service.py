"""Service tests for :mod:`app.services.batch_service` — review-queue batch actions.

The rules these tests protect:

* **One refused item never fails the batch.** Every named product gets a row
  (``SUCCEEDED`` / ``SKIPPED`` / ``FAILED``) with a stable code and message.
* **Batch postage is local and narrow.** DRAFT, APPROVED and PUBLISH_FAILED products accept
  a preset; locked statuses and items with a pinned ``fulfillment_policy_id`` are skipped,
  an item already holding the preset is reported unchanged, and an unknown preset is a
  request-level ``422`` before anything changes.
* **Batch approve isolates validation failures.** A draft that fails validation comes back
  as ``FAILED`` with the same ``fields`` map the single-item endpoint returns, while the
  valid drafts in the same selection still approve and get their audit row.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.exceptions import ValidationAppError
from app.db.enums import ProductStatus
from app.models.product import Product
from app.services import batch_service
from app.services.ebay import mapper
from sqlalchemy.orm import Session

from product_factory import detail, make_product

PRODUCTS = "/api/v1/products"


def _set_status(db: Session, product_id: int, status: ProductStatus) -> None:
    product = db.get(Product, product_id)
    assert product is not None
    product.status = status
    db.flush()


def test_assign_postage_preset_edits_drafts_skips_locked_pinned_and_missing(
    client, inbox: Path, db_session: Session
) -> None:
    draft = make_product(client, inbox, title="Postage draft")
    approved = make_product(client, inbox, title="Postage approved")
    published = make_product(client, inbox, title="Postage published")
    pinned = make_product(
        client,
        inbox,
        title="Postage pinned",
        patch={"fulfillment_policy_id": "6000000001"},
    )
    assert client.post(f"{PRODUCTS}/{approved.product_id}/approve").status_code == 200
    _set_status(db_session, published.product_id, ProductStatus.PUBLISHED)

    outcome = batch_service.assign_postage_preset(
        db_session,
        [
            draft.product_id,
            approved.product_id,
            published.product_id,
            pinned.product_id,
            999_999,
        ],
        " Small_Parcel ",
    )
    db_session.commit()

    assert outcome.action == "POSTAGE_PRESET_ASSIGN"
    assert (outcome.total, outcome.succeeded, outcome.skipped, outcome.failed) == (5, 2, 2, 1)
    by_id = {row.product_id: row for row in outcome.results}
    assert by_id[draft.product_id].outcome == "SUCCEEDED"
    assert by_id[approved.product_id].outcome == "SUCCEEDED"
    assert by_id[published.product_id].outcome == "SKIPPED"
    assert by_id[published.product_id].code == batch_service.CODE_STATUS_LOCKED
    assert by_id[pinned.product_id].outcome == "SKIPPED"
    assert by_id[pinned.product_id].code == batch_service.CODE_POLICY_PINNED
    assert by_id[999_999].outcome == "FAILED"
    assert by_id[999_999].code == batch_service.CODE_NOT_FOUND

    assert detail(client, draft.product_id)["postage_preset"] == "small_parcel"
    assert detail(client, approved.product_id)["postage_preset"] == "small_parcel"
    assert detail(client, published.product_id)["postage_preset"] is None
    assert detail(client, pinned.product_id)["postage_preset"] is None

    # Re-running for an item that already holds the preset is a no-op, not an update.
    repeat = batch_service.assign_postage_preset(db_session, [draft.product_id], "small_parcel")
    assert repeat.skipped == 1
    assert repeat.results[0].code == batch_service.CODE_UNCHANGED

    # Clearing with None resets editable items; a pinned policy still wins.
    cleared = batch_service.assign_postage_preset(
        db_session, [draft.product_id, pinned.product_id], None
    )
    db_session.commit()
    assert cleared.succeeded == 1
    cleared_by_id = {row.product_id: row for row in cleared.results}
    assert cleared_by_id[draft.product_id].outcome == "SUCCEEDED"
    assert cleared_by_id[pinned.product_id].code == batch_service.CODE_POLICY_PINNED
    assert detail(client, draft.product_id)["postage_preset"] is None


def test_assign_postage_preset_rejects_an_unknown_preset_before_any_change(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, title="Postage unknown")

    with pytest.raises(ValidationAppError) as excinfo:
        batch_service.assign_postage_preset(db_session, [seeded.product_id], "drone_drop")

    assert excinfo.value.code == mapper.POSTAGE_PRESET_UNKNOWN_CODE
    assert detail(client, seeded.product_id)["postage_preset"] is None


def test_approve_products_isolates_rejected_drafts_and_skips_non_drafts(
    client, inbox: Path, db_session: Session
) -> None:
    good = make_product(client, inbox, title="Approve good")
    broken = make_product(client, inbox, title="Approve broken", price_cents=None)
    already = make_product(client, inbox, title="Approve already")
    assert client.post(f"{PRODUCTS}/{already.product_id}/approve").status_code == 200

    outcome = batch_service.approve_products(
        db_session,
        [good.product_id, broken.product_id, already.product_id, 999_999],
    )
    db_session.commit()

    assert outcome.action == "APPROVE"
    assert (outcome.total, outcome.succeeded, outcome.skipped, outcome.failed) == (4, 1, 1, 2)
    by_id = {row.product_id: row for row in outcome.results}
    assert by_id[good.product_id].outcome == "SUCCEEDED"
    assert by_id[broken.product_id].outcome == "FAILED"
    assert by_id[broken.product_id].code == "APPROVAL_VALIDATION_FAILED"
    assert "price_cents" in (by_id[broken.product_id].fields or {})
    assert by_id[already.product_id].outcome == "SKIPPED"
    assert by_id[already.product_id].code == batch_service.CODE_NOT_DRAFT
    assert by_id[999_999].outcome == "FAILED"
    assert by_id[999_999].code == batch_service.CODE_NOT_FOUND

    assert detail(client, good.product_id)["status"] == "APPROVED"
    assert detail(client, broken.product_id)["status"] == "DRAFT"
    assert detail(client, already.product_id)["status"] == "APPROVED"
    history_good = client.get(f"{PRODUCTS}/{good.product_id}/history").json()
    assert [(row["from_status"], row["to_status"]) for row in history_good] == [
        ("DRAFT", "APPROVED")
    ]
    assert client.get(f"{PRODUCTS}/{broken.product_id}/history").json() == []
