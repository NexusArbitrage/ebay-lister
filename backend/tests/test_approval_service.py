"""Approval rules and status transitions (PLAN.md §4.4).

The point of this file is the *matrix*: every blocking condition, one at a time, plus the two
fields that must never block (``storage_bin``, ``product_code``). The tests call the service
directly and assert on the exception payload and on the database, because "status stays
DRAFT and no history row was written" is exactly what a partial transition would break.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.exceptions import ConflictError, NotFoundError, ValidationAppError
from app.db.enums import AspectCardinality, AspectMode, ProductStatus, StatusActor
from app.models.ebay import EbayCategory, EbayCategoryAspect
from app.schemas.product import TITLE_MAX_CHARS
from app.services import approval_service, listing_service
from sqlalchemy.orm import Session

from product_factory import active_photo_ids, detail, make_product


def _status(client, product_id: int) -> str:
    return detail(client, product_id)["status"]


# --------------------------------------------------------------------------- #
# The happy path
# --------------------------------------------------------------------------- #
def test_a_complete_draft_approves_without_bin_or_code(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox)

    body = detail(client, seeded.product_id)
    assert body["storage_bin"] is None
    assert body["product_code"] is None

    outcome = approval_service.approve_product(db_session, seeded.product_id)
    db_session.commit()

    assert outcome.product.status is ProductStatus.APPROVED
    assert outcome.history.from_status is ProductStatus.DRAFT
    assert outcome.history.to_status is ProductStatus.APPROVED
    assert outcome.history.actor is StatusActor.USER
    assert _status(client, seeded.product_id) == "APPROVED"


def test_approval_writes_exactly_one_history_row(client, inbox: Path, db_session: Session) -> None:
    seeded = make_product(client, inbox)
    assert listing_service.get_product_detail(db_session, seeded.product_id) is not None

    approval_service.approve_product(db_session, seeded.product_id)
    db_session.commit()

    history = approval_service.get_product_history(db_session, seeded.product_id)
    assert len(history) == 1
    assert (history[0].from_status, history[0].to_status) == (
        ProductStatus.DRAFT,
        ProductStatus.APPROVED,
    )


# --------------------------------------------------------------------------- #
# The blocking matrix
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("patch", "field"),
    [
        ({"title": "   "}, "title"),
        ({"price_cents": None}, "price_cents"),
        ({"price_cents": 0}, "price_cents"),
        ({"condition_code": None}, "condition_code"),
        ({"category_id": None}, "category_id"),
    ],
    ids=["blank-title", "missing-price", "zero-price", "missing-condition", "missing-category"],
)
def test_each_missing_field_blocks_approval(
    client,
    inbox: Path,
    db_session: Session,
    patch: dict[str, object],
    field: str,
) -> None:
    seeded = make_product(client, inbox)
    assert client.patch(f"/api/v1/products/{seeded.product_id}", json=patch).status_code == 200

    with pytest.raises(ValidationAppError) as caught:
        approval_service.approve_product(db_session, seeded.product_id)

    assert caught.value.code == approval_service.APPROVAL_ERROR_CODE
    assert caught.value.status_code == 422
    assert set(caught.value.details["fields"]) == {field}
    assert caught.value.details["product_id"] == seeded.product_id
    assert _status(client, seeded.product_id) == "DRAFT"
    assert approval_service.get_product_history(db_session, seeded.product_id) == []


def test_a_listing_without_photos_is_blocked(client, inbox: Path, db_session: Session) -> None:
    seeded = make_product(client, inbox)
    for photo_id in active_photo_ids(client, seeded.product_id):
        response = client.post(f"/api/v1/products/{seeded.product_id}/photos/{photo_id}/exclude")
        assert response.status_code == 200, response.text

    with pytest.raises(ValidationAppError) as caught:
        approval_service.approve_product(db_session, seeded.product_id)

    assert set(caught.value.details["fields"]) == {"photos"}
    assert _status(client, seeded.product_id) == "DRAFT"


def test_every_blocking_field_is_reported_at_once(client, inbox: Path, db_session: Session) -> None:
    seeded = make_product(client, inbox)
    response = client.patch(
        f"/api/v1/products/{seeded.product_id}",
        json={"title": "", "price_cents": None, "condition_code": None, "category_id": None},
    )
    assert response.status_code == 200, response.text

    with pytest.raises(ValidationAppError) as caught:
        approval_service.approve_product(db_session, seeded.product_id)

    assert set(caught.value.details["fields"]) == {
        "title",
        "price_cents",
        "condition_code",
        "category_id",
    }


def test_a_title_over_the_ebay_limit_is_reported(client, inbox: Path, db_session: Session) -> None:
    """The PATCH schema already caps the title; the rule still guards stored data."""
    seeded = make_product(client, inbox)
    product = listing_service.get_product(db_session, seeded.product_id)
    product.title = "x" * (TITLE_MAX_CHARS + 1)
    db_session.commit()

    errors = approval_service.validate_for_approval(db_session, product)

    assert errors["title"] == approval_service.MSG_TITLE_TOO_LONG


# --------------------------------------------------------------------------- #
# Category verification against the Step 6 cache
# --------------------------------------------------------------------------- #
def test_categories_are_only_verified_once_the_cache_has_rows(
    client, inbox: Path, db_session: Session
) -> None:
    listed = make_product(client, inbox, category_id="15687")
    product = listing_service.get_product(db_session, listed.product_id)

    # No taxonomy sync yet: a non-empty id is all Step 5 can check.
    assert approval_service.validate_for_approval(db_session, product) == {}

    db_session.add(
        EbayCategory(
            category_tree_id="0",
            category_id="15687",
            name="Men's T-Shirts",
            marketplace_id="EBAY_US",
        )
    )
    db_session.commit()

    unknown = make_product(client, inbox, category_id="99999")
    errors = approval_service.validate_for_approval(
        db_session, listing_service.get_product(db_session, unknown.product_id)
    )
    assert "99999" in errors["category_id"]

    assert "category_id" not in approval_service.validate_for_approval(db_session, product)


def test_a_parent_category_is_rejected_once_the_cache_knows_it(
    client, inbox: Path, db_session: Session
) -> None:
    """eBay creates an offer in a parent category but refuses to publish it — catch it early."""
    listed = make_product(client, inbox, category_id="182064")
    db_session.add(
        EbayCategory(
            category_tree_id="3",
            category_id="182064",
            name="Smart Watch Accessories",
            marketplace_id="EBAY_US",
            is_leaf=False,
        )
    )
    db_session.commit()

    errors = approval_service.validate_for_approval(
        db_session, listing_service.get_product(db_session, listed.product_id)
    )

    assert errors["category_id"].startswith(approval_service.MSG_CATEGORY_NOT_LEAF)
    assert "182064" in errors["category_id"]


# --------------------------------------------------------------------------- #
# Category-required item specifics (the cached aspect rules)
# --------------------------------------------------------------------------- #
def _cache_aspects(
    db: Session,
    *,
    category_id: str = "15687",
    name: str = "Brand",
    is_required: bool = True,
    allowed_values: list[str] | None = None,
    mode: AspectMode | None = AspectMode.SELECTION_ONLY,
) -> None:
    """Put one aspect rule in the cache, exactly as ``sync_category_aspects`` would."""
    db.add(
        EbayCategoryAspect(
            category_tree_id="0",
            category_id=category_id,
            aspect_name=name,
            is_required=is_required,
            aspect_mode=mode,
            cardinality=AspectCardinality.SINGLE,
            allowed_values=allowed_values,
        )
    )
    db.commit()


def test_a_missing_required_aspect_blocks_approval(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, brand=None)
    _cache_aspects(db_session, name="Colour")

    with pytest.raises(ValidationAppError) as caught:
        approval_service.approve_product(db_session, seeded.product_id)

    assert set(caught.value.details["fields"]) == {"item_specifics"}
    assert "Colour" in caught.value.details["fields"]["item_specifics"]
    assert _status(client, seeded.product_id) == "DRAFT"


def test_the_brand_column_answers_a_required_brand_aspect(
    client, inbox: Path, db_session: Session
) -> None:
    """The mapper mirrors ``products.brand`` into the aspects, so it must count here too."""
    # Case is ignored on the way in, and eBay's spelling is applied to the payload later.
    seeded = make_product(client, inbox, brand="screen stars")
    _cache_aspects(db_session, allowed_values=["Screen Stars", "Screen Stars II"])

    product = listing_service.get_product(db_session, seeded.product_id)
    assert approval_service.validate_for_approval(db_session, product) == {}


def test_an_mpn_row_answers_a_required_manufacturer_part_number_aspect(
    client, inbox: Path, db_session: Session
) -> None:
    """SKU-0011: eBay's list asks for ``Manufacturer Part Number``; the draft says ``MPN``.

    ``MPN`` and ``Manufacturer Part Number`` are the same fact, so the alias answers the required
    aspect — with ``product_code`` unset, exactly as a draft written before the category was
    picked has it.
    """
    seeded = make_product(
        client,
        inbox,
        brand="Garmin",
        patch={"item_specifics": {"Brand": "Garmin", "MPN": "Does not apply"}},
    )
    _cache_aspects(db_session, name="Manufacturer Part Number", mode=AspectMode.FREE_TEXT)

    product = listing_service.get_product(db_session, seeded.product_id)
    assert product.product_code is None
    assert approval_service.check_item_specifics(db_session, product) is None
    assert approval_service.validate_for_approval(db_session, product) == {}


def test_the_product_code_column_answers_a_required_manufacturer_part_number_aspect(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, brand="Garmin", product_code="010-02060")
    _cache_aspects(db_session, name="Manufacturer Part Number", mode=AspectMode.FREE_TEXT)

    product = listing_service.get_product(db_session, seeded.product_id)
    assert approval_service.validate_for_approval(db_session, product) == {}


def test_an_empty_mpn_alias_still_blocks_a_required_manufacturer_part_number(
    client, inbox: Path, db_session: Session
) -> None:
    """The alias only counts when it holds something — a blank ``MPN`` answers nothing."""
    seeded = make_product(client, inbox, brand=None)
    _cache_aspects(db_session, name="Manufacturer Part Number", mode=AspectMode.FREE_TEXT)

    product = listing_service.get_product(db_session, seeded.product_id)
    product.item_specifics = {"MPN": "   "}
    db_session.commit()
    assert approval_service.check_item_specifics(db_session, product) == (
        approval_service.MSG_SPECIFICS_REQUIRED.format(names="Manufacturer Part Number")
    )


def test_an_off_list_selection_value_blocks_approval(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, patch={"item_specifics": {"Type": "T-Shirt"}})
    _cache_aspects(
        db_session,
        name="Condition type",
        is_required=False,
        allowed_values=["New", "Used"],
    )

    product = listing_service.get_product(db_session, seeded.product_id)
    errors = approval_service.validate_for_approval(db_session, product)
    assert "item_specifics" not in errors  # nothing says "New" or "Used" — and nothing must

    product.item_specifics = {**product.item_specifics, "Condition type": "Minty"}
    db_session.commit()
    errors = approval_service.validate_for_approval(db_session, product)
    assert errors["item_specifics"] == (
        approval_service.MSG_SPECIFICS_SELECTION.format(
            name="Condition type", allowed="New, Used"
        )
        + " Got: Minty."
    )


def test_a_case_only_difference_is_not_a_selection_failure(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, brand=None, patch={"item_specifics": {"Brand": "nike"}})
    _cache_aspects(db_session, allowed_values=["Nike", "Adidas"])

    product = listing_service.get_product(db_session, seeded.product_id)

    assert approval_service.validate_for_approval(db_session, product) == {}


def test_the_aspect_check_is_skipped_while_the_cache_is_empty(
    client, inbox: Path, db_session: Session
) -> None:
    """Never fetched means nothing to enforce: drafting must not depend on an eBay call."""
    seeded = make_product(client, inbox, brand=None)

    product = listing_service.get_product(db_session, seeded.product_id)

    assert approval_service.validate_for_approval(db_session, product) == {}


# --------------------------------------------------------------------------- #
# Status gates
# --------------------------------------------------------------------------- #
def test_approving_twice_is_a_conflict(client, inbox: Path, db_session: Session) -> None:
    seeded = make_product(client, inbox)
    approval_service.approve_product(db_session, seeded.product_id)
    db_session.commit()

    with pytest.raises(ConflictError) as caught:
        approval_service.approve_product(db_session, seeded.product_id)

    assert caught.value.code == "INVALID_STATUS_TRANSITION"
    assert caught.value.status_code == 409
    assert caught.value.details["status"] == "APPROVED"
    assert len(approval_service.get_product_history(db_session, seeded.product_id)) == 1


def test_unapproving_a_draft_is_a_conflict(client, inbox: Path, db_session: Session) -> None:
    seeded = make_product(client, inbox)

    with pytest.raises(ConflictError) as caught:
        approval_service.unapprove_product(db_session, seeded.product_id)

    assert caught.value.details["expected"] == "APPROVED"
    assert _status(client, seeded.product_id) == "DRAFT"


def test_unknown_products_are_404s(db_session: Session) -> None:
    with pytest.raises(NotFoundError):
        approval_service.approve_product(db_session, 999_999)
    with pytest.raises(NotFoundError):
        approval_service.unapprove_product(db_session, 999_999)
    with pytest.raises(NotFoundError):
        approval_service.archive_product(db_session, 999_999)
    with pytest.raises(NotFoundError):
        approval_service.get_product_history(db_session, 999_999)


# --------------------------------------------------------------------------- #
# Transitions and the audit trail
# --------------------------------------------------------------------------- #
def test_unapprove_returns_an_approved_product_to_draft(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox)
    approval_service.approve_product(db_session, seeded.product_id)
    db_session.commit()

    outcome = approval_service.unapprove_product(db_session, seeded.product_id)
    db_session.commit()

    assert outcome.product.status is ProductStatus.DRAFT
    assert outcome.history.from_status is ProductStatus.APPROVED
    assert outcome.history.to_status is ProductStatus.DRAFT
    assert _status(client, seeded.product_id) == "DRAFT"


def test_archive_stamps_the_timestamp_and_records_history(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox)

    outcome = approval_service.archive_product(db_session, seeded.product_id)
    db_session.commit()

    assert outcome.product.status is ProductStatus.ARCHIVED
    assert outcome.product.archived_at is not None
    body = detail(client, seeded.product_id)
    assert body["status"] == "ARCHIVED"
    assert body["archived_at"] is not None

    with pytest.raises(ConflictError):
        approval_service.archive_product(db_session, seeded.product_id)


def test_history_is_chronological_and_chained(client, inbox: Path, db_session: Session) -> None:
    seeded = make_product(client, inbox)

    approval_service.approve_product(db_session, seeded.product_id)
    db_session.commit()
    approval_service.unapprove_product(db_session, seeded.product_id)
    db_session.commit()
    approval_service.archive_product(db_session, seeded.product_id)
    db_session.commit()

    history = approval_service.get_product_history(db_session, seeded.product_id)

    assert [(row.from_status, row.to_status) for row in history] == [
        (ProductStatus.DRAFT, ProductStatus.APPROVED),
        (ProductStatus.APPROVED, ProductStatus.DRAFT),
        (ProductStatus.DRAFT, ProductStatus.ARCHIVED),
    ]
    assert all(row.actor is StatusActor.USER for row in history)
    assert [row.created_at for row in history] == sorted(row.created_at for row in history)


def test_storage_bin_stays_editable_after_publishing(
    client, inbox: Path, db_session: Session
) -> None:
    """Plan A3: the shelf position changes without the listing changing."""
    seeded = make_product(client, inbox, storage_bin="BIN-C1")
    product = listing_service.get_product(db_session, seeded.product_id)
    product.status = ProductStatus.PUBLISHED
    db_session.commit()

    for value in ("BIN-D4", None):
        response = client.patch(
            f"/api/v1/products/{seeded.product_id}", json={"storage_bin": value}
        )
        assert response.status_code == 200, response.text
        assert response.json()["storage_bin"] == value
        assert response.json()["status"] == "PUBLISHED"


# --------------------------------------------------------------------------- #
# P4 copy guardrails (stored data that bypassed the PATCH handler)
# --------------------------------------------------------------------------- #
def test_approval_blocks_banned_copy_and_an_unjustified_condition_section(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox)
    product = listing_service.get_product(db_session, seeded.product_id)

    product.description = "Replica band tee."
    db_session.commit()
    errors = approval_service.validate_for_approval(db_session, product)
    assert "Replica" in errors["description"]

    product.description = "Black tee.\n\nCondition: Excellent\n\nClean throughout."
    product.notes = "no flaws"
    db_session.commit()
    errors = approval_service.validate_for_approval(db_session, product)
    assert "Condition/Flaw section" in errors["description"]

    with pytest.raises(ValidationAppError) as caught:
        approval_service.approve_product(db_session, seeded.product_id)
    assert caught.value.code == approval_service.APPROVAL_ERROR_CODE
    assert "description" in caught.value.details["fields"]
    assert _status(client, seeded.product_id) == "DRAFT"


def test_approval_requires_the_bare_product_code_footer(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox)
    product = listing_service.get_product(db_session, seeded.product_id)
    product.description = "Black cotton tee."
    product.product_code = "774920"
    db_session.commit()

    errors = approval_service.validate_for_approval(db_session, product)

    assert 'bare product code "774920"' in errors["description"]

    product.description = "Black cotton tee.\n\n774920"
    db_session.commit()
    assert approval_service.validate_for_approval(db_session, product) == {}
