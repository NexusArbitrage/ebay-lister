"""Service-level tests for the review queue's read/write layer (PLAN.md §4.4).

These drive :mod:`app.services.listing_service` directly against the migrated test database,
with the products themselves created by the real ingest pipeline (``product_factory``). The
HTTP contract is covered separately in ``test_products_api.py``; here the point is the
query/ordering/photo logic, where a subtle bug (wrong FIFO order, a photo losing primary
status) would be invisible to an API test that only compares JSON shapes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.exceptions import ConflictError, NotFoundError, ValidationAppError
from app.db.enums import ProductStatus
from app.schemas.product import ProductUpdate
from app.services import listing_service
from sqlalchemy.orm import Session

from product_factory import detail, label_photo_id, make_product


# --------------------------------------------------------------------------- #
# Filtering, search, pagination
# --------------------------------------------------------------------------- #
def test_archived_products_are_hidden_unless_requested(
    client, inbox: Path, db_session: Session
) -> None:
    kept = make_product(client, inbox, title="Keep me")
    gone = make_product(client, inbox, title="Archive me")
    assert client.post(f"/api/v1/products/{gone.product_id}/archive").status_code == 200

    items, total = listing_service.list_products(db_session)
    assert total == 1
    assert [summary.product.id for summary in items] == [kept.product_id]

    archived, archived_total = listing_service.list_products(
        db_session, status=ProductStatus.ARCHIVED
    )
    assert archived_total == 1
    assert archived[0].product.id == gone.product_id


def test_search_covers_sku_title_brand_and_product_code(
    client, inbox: Path, db_session: Session
) -> None:
    tee = make_product(
        client,
        inbox,
        title="Faded Nirvana Tee",
        brand="Screen Stars",
        product_code="PC-774920",
    )
    jacket = make_product(client, inbox, title="Leather Bomber Jacket", brand="Schott")

    by_title, _ = listing_service.list_products(db_session, q="nirvana")
    assert [summary.product.id for summary in by_title] == [tee.product_id]

    by_brand, _ = listing_service.list_products(db_session, q="SCHOTT")
    assert [summary.product.id for summary in by_brand] == [jacket.product_id]

    by_code, _ = listing_service.list_products(db_session, q="774920")
    assert [summary.product.id for summary in by_code] == [tee.product_id]

    by_sku, _ = listing_service.list_products(db_session, q=jacket.sku_code.lower())
    assert [summary.product.id for summary in by_sku] == [jacket.product_id]

    nothing, total = listing_service.list_products(db_session, q="no-such-thing")
    assert nothing == []


def test_storage_bin_and_ai_filters(client, inbox: Path, db_session: Session) -> None:
    binned = make_product(client, inbox, title="In the bin", storage_bin="BIN-A3")
    unbinned = make_product(client, inbox, title="Not binned")

    generated = client.post(f"/api/v1/products/{binned.product_id}/generate", json={"force": False})
    assert generated.status_code == 200, generated.text
    assert generated.json()["succeeded"] is True

    by_bin, bin_total = listing_service.list_products(db_session, storage_bin=" bin-a3 ")
    assert bin_total == 1
    assert by_bin[0].product.id == binned.product_id

    with_ai, ai_total = listing_service.list_products(db_session, has_ai=True)
    assert ai_total == 1
    assert with_ai[0].product.id == binned.product_id
    assert with_ai[0].product.ai_generated_at is not None

    without_ai, without_total = listing_service.list_products(db_session, has_ai=False)
    assert without_total == 1
    assert without_ai[0].product.id == unbinned.product_id


def test_pagination_reports_the_full_total(client, inbox: Path, db_session: Session) -> None:
    for index in range(3):
        make_product(client, inbox, title=f"Draft {index}")

    first, total = listing_service.list_products(db_session, page=1, page_size=2)
    second, second_total = listing_service.list_products(db_session, page=2, page_size=2)

    assert total == second_total == 3
    assert len(first) == 2
    assert len(second) == 1
    assert {summary.product.id for summary in first}.isdisjoint(
        {summary.product.id for summary in second}
    )


def test_unknown_sort_is_rejected(client, inbox: Path, db_session: Session) -> None:
    make_product(client, inbox)

    with pytest.raises(ValidationAppError) as caught:
        listing_service.list_products(db_session, sort="sideways")

    assert caught.value.code == "INVALID_SORT"
    assert caught.value.status_code == 422
    assert "oldest" in caught.value.details["allowed"]


# --------------------------------------------------------------------------- #
# Review queue
# --------------------------------------------------------------------------- #
def test_review_queue_is_fifo_and_counts_badges(client, inbox: Path, db_session: Session) -> None:
    oldest = make_product(client, inbox, title="First in")
    middle = make_product(client, inbox, title="Second in")
    newest = make_product(client, inbox, title="Third in")

    queue = listing_service.get_review_queue(db_session)
    assert [summary.product.id for summary in queue.items] == [
        oldest.product_id,
        middle.product_id,
        newest.product_id,
    ]
    assert queue.counts.draft_count == 3
    assert queue.counts.draft_missing_ai_count == 3
    assert queue.counts.approved_count == 0

    assert client.post(f"/api/v1/products/{middle.product_id}/approve").status_code == 200

    after = listing_service.get_review_queue(db_session)
    assert [summary.product.id for summary in after.items] == [
        oldest.product_id,
        newest.product_id,
    ]
    assert after.counts.draft_count == 2
    assert after.counts.approved_count == 1

    client.post(f"/api/v1/products/{oldest.product_id}/generate", json={"force": False})

    assert listing_service.queue_counts(db_session).draft_missing_ai_count == 1


# --------------------------------------------------------------------------- #
# Detail assembly
# --------------------------------------------------------------------------- #
def test_detail_separates_active_and_excluded_photos(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, extra_photos=2)

    detail = listing_service.get_product_detail(db_session, seeded.product_id)

    assert detail.active_photo_count == 2
    assert detail.photo_count == 3  # two listing shots + the excluded label
    assert [photo.sort_index for photo in detail.photos] == [1, 2]
    assert detail.photos[0].is_primary is True
    assert all(not photo.is_qr_boundary for photo in detail.photos)
    assert [photo.is_qr_boundary for photo in detail.excluded_photos] == [True]
    assert detail.latest_generation is None


def test_detail_carries_the_latest_generation(client, inbox: Path, db_session: Session) -> None:
    seeded = make_product(client, inbox)
    assert (
        client.post(
            f"/api/v1/products/{seeded.product_id}/generate", json={"force": False}
        ).status_code
        == 200
    )

    detail = listing_service.get_product_detail(db_session, seeded.product_id)

    assert detail.latest_generation is not None
    assert detail.latest_generation.status.value == "SUCCESS"
    assert detail.latest_generation.product_id == seeded.product_id


def test_unknown_product_is_a_404(db_session: Session) -> None:
    with pytest.raises(NotFoundError):
        listing_service.get_product_detail(db_session, 999_999)


# --------------------------------------------------------------------------- #
# Editing
# --------------------------------------------------------------------------- #
def test_update_is_partial_and_can_clear_optional_fields(
    client, inbox: Path, db_session: Session
) -> None:
    """Apply a partial edit. Absent keys are left alone; explicit ``null`` clears a field."""
    seeded = make_product(client, inbox, storage_bin="BIN-B1", notes="keep me")

    listing_service.update_product(
        db_session,
        seeded.product_id,
        ProductUpdate(title="  Renamed draft  ", item_specifics={" Size ": " L ", "": "drop"}),
    )
    db_session.commit()

    body = detail(client, seeded.product_id)
    assert body["title"] == "Renamed draft"
    assert body["item_specifics"] == {"Size": "L"}
    assert body["storage_bin"] == "BIN-B1"  # untouched by a partial edit
    assert body["notes"] == "keep me"

    listing_service.update_product(
        db_session, seeded.product_id, ProductUpdate(storage_bin=None, notes=None)
    )
    db_session.commit()

    cleared = detail(client, seeded.product_id)
    assert cleared["storage_bin"] is None
    assert cleared["notes"] is None
    assert cleared["title"] == "Renamed draft"


# --------------------------------------------------------------------------- #
# Photo ordering and curation
# --------------------------------------------------------------------------- #
def test_reorder_numbers_from_zero_and_moves_primary(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, extra_photos=3)
    listed = listing_service.get_product_detail(db_session, seeded.product_id)
    ids = [photo.id for photo in listed.photos]
    assert len(ids) == 3

    ordered = listing_service.reorder_photos(db_session, seeded.product_id, list(reversed(ids)))
    db_session.commit()

    assert [photo.id for photo in ordered] == list(reversed(ids))
    reloaded = listing_service.get_product_detail(db_session, seeded.product_id)
    assert [photo.sort_index for photo in reloaded.photos] == [0, 1, 2]
    assert [photo.id for photo in reloaded.photos] == list(reversed(ids))
    assert [photo.is_primary for photo in reloaded.photos] == [True, False, False]


def test_reorder_requires_every_active_photo_exactly_once(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    ids = [
        photo.id
        for photo in listing_service.get_product_detail(db_session, seeded.product_id).photos
    ]

    with pytest.raises(ValidationAppError) as partial:
        listing_service.reorder_photos(db_session, seeded.product_id, ids[:1])
    assert partial.value.code == "INVALID_PHOTO_ORDER"
    assert partial.value.details["missing"] == sorted(ids[1:])

    with pytest.raises(ValidationAppError) as duplicate:
        listing_service.reorder_photos(db_session, seeded.product_id, [ids[0], ids[0]])
    assert duplicate.value.details["duplicates"] == [ids[0]]

    with pytest.raises(ValidationAppError) as unknown:
        listing_service.reorder_photos(db_session, seeded.product_id, [*ids, 999_999])
    assert unknown.value.details["unknown"] == [999_999]

    # Nothing was renumbered by the rejected attempts.
    reloaded = listing_service.get_product_detail(db_session, seeded.product_id)
    assert [photo.id for photo in reloaded.photos] == ids


def test_excluding_the_primary_promotes_the_next_photo(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    before = listing_service.get_product_detail(db_session, seeded.product_id)
    primary, successor = before.photos[0], before.photos[1]

    mutation = listing_service.exclude_photo(db_session, seeded.product_id, primary.id)
    db_session.commit()

    assert mutation.photo.status.value == "EXCLUDED"
    assert mutation.photo.is_primary is False
    assert mutation.promoted is not None and mutation.promoted.id == successor.id

    after = listing_service.get_product_detail(db_session, seeded.product_id)
    assert [photo.id for photo in after.photos] == [successor.id]
    assert after.photos[0].is_primary is True
    excluded_ids = {photo.id for photo in after.excluded_photos}
    assert excluded_ids == {primary.id, *[photo.id for photo in before.excluded_photos]}


def test_excluding_the_only_photo_leaves_no_primary(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox)
    only = listing_service.get_product_detail(db_session, seeded.product_id).photos[0]

    mutation = listing_service.exclude_photo(db_session, seeded.product_id, only.id)
    db_session.commit()

    assert mutation.promoted is None
    detail = listing_service.get_product_detail(db_session, seeded.product_id)
    assert detail.photos == []
    assert detail.active_photo_count == 0


def test_excluding_twice_conflicts_and_restore_appends(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    photos = listing_service.get_product_detail(db_session, seeded.product_id).photos
    secondary = photos[1]

    listing_service.exclude_photo(db_session, seeded.product_id, secondary.id)
    db_session.commit()

    with pytest.raises(ConflictError) as already:
        listing_service.exclude_photo(db_session, seeded.product_id, secondary.id)
    assert already.value.code == "PHOTO_ALREADY_EXCLUDED"

    restored = listing_service.restore_photo(db_session, seeded.product_id, secondary.id)
    db_session.commit()

    assert restored.photo.status.value == "INGESTED"
    assert restored.photo.is_primary is False  # the current primary kept its place
    detail = listing_service.get_product_detail(db_session, seeded.product_id)
    assert [photo.id for photo in detail.photos] == [photos[0].id, secondary.id]
    # Appended after the photos that stayed, so the existing ordering is untouched.
    assert [photo.sort_index for photo in detail.photos] == [photos[0].sort_index, 2]

    with pytest.raises(ConflictError) as not_excluded:
        listing_service.restore_photo(db_session, seeded.product_id, secondary.id)
    assert not_excluded.value.code == "PHOTO_NOT_EXCLUDED"


def test_a_restored_photo_becomes_primary_when_none_is_left(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox)
    only = listing_service.get_product_detail(db_session, seeded.product_id).photos[0]
    listing_service.exclude_photo(db_session, seeded.product_id, only.id)
    db_session.commit()

    listing_service.restore_photo(db_session, seeded.product_id, only.id)
    db_session.commit()

    detail = listing_service.get_product_detail(db_session, seeded.product_id)
    assert [photo.is_primary for photo in detail.photos] == [True]


def test_the_qr_label_photo_can_never_be_restored(client, inbox: Path, db_session: Session) -> None:
    seeded = make_product(client, inbox)

    with pytest.raises(ValidationAppError) as caught:
        listing_service.restore_photo(
            db_session, seeded.product_id, label_photo_id(client, seeded.product_id)
        )

    assert caught.value.code == "CANNOT_RESTORE_LABEL_PHOTO"
    assert caught.value.status_code == 422


def test_a_foreign_photo_id_is_a_404(client, inbox: Path, db_session: Session) -> None:
    """A photo belonging to another product is indistinguishable from a missing one."""
    mine = make_product(client, inbox)
    other = make_product(client, inbox)

    with pytest.raises(NotFoundError) as foreign:
        listing_service.exclude_photo(db_session, mine.product_id, other.photo_ids[-1])
    assert foreign.value.details == {"product_id": mine.product_id, "photo_id": other.photo_ids[-1]}

    with pytest.raises(NotFoundError):
        listing_service.restore_photo(db_session, mine.product_id, 999_999)
