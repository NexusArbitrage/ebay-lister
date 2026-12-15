"""In-app photo editing (rotate / crop / delete) and the photo-set lock (Step 5).

The review queue's destructive edits rewrite ``processed/<SKU>/NN.jpg`` in place, so these
tests assert on real bytes on disk: the dimensions of the archive copy, the rewritten
thumbnail, the revision cache-buster, and the local files disappearing on delete. Lock and
auto-unapprove behaviour is asserted both at the service layer and over HTTP.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.exceptions import ConflictError
from app.core.paths import get_data_paths
from app.db.base import session_scope
from app.db.enums import PhotoStatus, ProductStatus
from app.models.photo import Photo
from app.models.product import Product
from app.services import ai_service, ebay, image_service, listing_service
from PIL import Image
from sqlalchemy.orm import Session

from product_factory import PRODUCTS, active_photo_ids, detail, label_photo_id, make_product


def _photo_row(photo_id: int) -> Photo:
    with session_scope() as db:
        photo = db.get(Photo, photo_id)
        assert photo is not None
        return photo


def _set_status(product_id: int, status: ProductStatus) -> None:
    from app.services import approval_service

    with session_scope() as db:
        product = db.get(Product, product_id)
        assert product is not None
        if status is ProductStatus.APPROVED:
            approval_service.record_status(db, product, ProductStatus.APPROVED)
        else:
            product.status = status


def _first_active_photo(client, product_id: int) -> int:
    return active_photo_ids(client, product_id)[0]


def _archive_image(photo: Photo) -> Image.Image:
    path = image_service.processed_file(get_data_paths(), photo.stored_path)
    with Image.open(path) as image:
        return image.copy()


# --------------------------------------------------------------------------- #
# Rotate
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("degrees", "expected"),
    [
        (90, (700, 900)),
        (180, (900, 700)),
        (270, (700, 900)),
        (-90, (700, 900)),
    ],
)
def test_rotate_transposes_pixels_and_bumps_revision(
    client, inbox: Path, degrees: int, expected: tuple[int, int]
) -> None:
    seeded = make_product(client, inbox)
    photo_id = _first_active_photo(client, seeded.product_id)
    before = _photo_row(photo_id)

    response = client.post(
        f"{PRODUCTS}/{seeded.product_id}/photos/{photo_id}/rotate", json={"degrees": degrees}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["photo"]["id"] == photo_id
    assert body["photo"]["revision"] == before.revision + 1
    assert (body["photo"]["width"], body["photo"]["height"]) == expected
    assert "&v=1" in body["photo"]["image_url"]

    stored = _photo_row(photo_id)
    assert stored.revision == 1
    assert stored.r2_key is None and stored.r2_url is None
    with Image.open(
        image_service.processed_file(get_data_paths(), stored.stored_path)
    ) as archived:
        assert archived.size == expected
    with Image.open(image_service.thumbnail_file(get_data_paths(), photo_id)) as thumb:
        assert max(thumb.size) <= image_service.get_settings().thumbnail_max_dimension
        # The thumbnail followed the rotation's aspect ratio.
        assert (thumb.width > thumb.height) == (expected[0] > expected[1])


def test_rotate_rejects_unsupported_degrees(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    photo_id = _first_active_photo(client, seeded.product_id)

    response = client.post(
        f"{PRODUCTS}/{seeded.product_id}/photos/{photo_id}/rotate", json={"degrees": 45}
    )

    assert response.status_code == 422
    assert _photo_row(photo_id).revision == 0


def test_rotate_invalidates_uploaded_status_and_r2_cache(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox)
    photo_id = _first_active_photo(client, seeded.product_id)
    with session_scope() as db:
        photo = db.get(Photo, photo_id)
        assert photo is not None
        photo.status = PhotoStatus.UPLOADED
        photo.r2_key = "ebay/SKU/1.jpg"
        photo.r2_url = "https://cdn.example.com/1.jpg"

    listing_service.rotate_photo(db_session, seeded.product_id, photo_id, 90)
    db_session.commit()

    stored = _photo_row(photo_id)
    assert stored.status is PhotoStatus.INGESTED
    assert stored.r2_key is None and stored.r2_url is None


# --------------------------------------------------------------------------- #
# Crop
# --------------------------------------------------------------------------- #
def test_crop_rewrites_the_archive_and_keeps_the_source_hash(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    photo_id = _first_active_photo(client, seeded.product_id)
    source_hash = _photo_row(photo_id).sha256

    response = client.post(
        f"{PRODUCTS}/{seeded.product_id}/photos/{photo_id}/crop",
        json={"x": 100, "y": 50, "width": 400, "height": 300},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["photo"]["width"], body["photo"]["height"]) == (400, 300)
    assert body["photo"]["revision"] == 1

    stored = _photo_row(photo_id)
    assert _archive_image(stored).size == (400, 300)
    assert stored.sha256 == source_hash  # the dedup key of the original bytes is never rewritten


def test_crop_clamps_a_box_that_overruns_the_edge(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    photo_id = _first_active_photo(client, seeded.product_id)

    response = client.post(
        f"{PRODUCTS}/{seeded.product_id}/photos/{photo_id}/crop",
        json={"x": 800, "y": 600, "width": 400, "height": 400},
    )

    assert response.status_code == 200, response.text
    assert (response.json()["photo"]["width"], response.json()["photo"]["height"]) == (100, 100)


def test_crop_box_outside_the_image_is_rejected(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    photo_id = _first_active_photo(client, seeded.product_id)

    response = client.post(
        f"{PRODUCTS}/{seeded.product_id}/photos/{photo_id}/crop",
        json={"x": 5000, "y": 5000, "width": 10, "height": 10},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_CROP_BOX"
    assert _photo_row(photo_id).revision == 0


# --------------------------------------------------------------------------- #
# Delete
# --------------------------------------------------------------------------- #
def test_delete_removes_the_row_and_all_local_files(client, inbox: Path) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    ids = active_photo_ids(client, seeded.product_id)
    target = ids[0]
    stored = _photo_row(target)
    paths = get_data_paths()
    archive = image_service.processed_file(paths, stored.stored_path)
    thumb = image_service.thumbnail_file(paths, target)
    ai_copy = image_service.ai_file(paths, target)
    assert archive.is_file() and thumb.is_file() and ai_copy.is_file()

    response = client.delete(f"{PRODUCTS}/{seeded.product_id}/photos/{target}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["deleted_photo_id"] == target
    assert body["unapproved"] is False
    assert [photo["id"] for photo in body["photos"]] == ids[1:]
    assert [photo["sort_index"] for photo in body["photos"]] == [0]
    assert body["photos"][0]["is_primary"] is True
    assert not archive.exists() and not thumb.exists() and not ai_copy.exists()
    assert client.get(f"/api/v1/media/photos/{target}").status_code == 404


def test_the_label_photo_cannot_be_deleted(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    label = label_photo_id(client, seeded.product_id)

    response = client.delete(f"{PRODUCTS}/{seeded.product_id}/photos/{label}")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "CANNOT_DELETE_LABEL_PHOTO"


# --------------------------------------------------------------------------- #
# Auto-unapprove when the last active photo goes
# --------------------------------------------------------------------------- #
def test_deleting_the_last_photo_unapproves_an_approved_product(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    assert client.post(f"{PRODUCTS}/{seeded.product_id}/approve").status_code == 200
    assert detail(client, seeded.product_id)["status"] == "APPROVED"
    photo_id = _first_active_photo(client, seeded.product_id)

    response = client.delete(f"{PRODUCTS}/{seeded.product_id}/photos/{photo_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["unapproved"] is True
    assert body["photos"] == []
    assert detail(client, seeded.product_id)["status"] == "DRAFT"
    history = client.get(f"{PRODUCTS}/{seeded.product_id}/history").json()
    latest = history[-1]
    assert latest["from_status"] == "APPROVED"
    assert latest["to_status"] == "DRAFT"
    assert latest["reason"] == listing_service.AUTO_UNAPPROVE_REASON


def test_excluding_the_last_photo_unapproves_an_approved_product(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    assert client.post(f"{PRODUCTS}/{seeded.product_id}/approve").status_code == 200
    photo_id = _first_active_photo(client, seeded.product_id)

    response = client.post(f"{PRODUCTS}/{seeded.product_id}/photos/{photo_id}/exclude")

    assert response.status_code == 200, response.text
    assert response.json()["unapproved"] is True
    assert detail(client, seeded.product_id)["status"] == "DRAFT"
    history = client.get(f"{PRODUCTS}/{seeded.product_id}/history").json()
    assert history[-1]["reason"] == listing_service.AUTO_UNAPPROVE_REASON


def test_edits_on_an_approved_product_keep_it_approved_while_a_photo_remains(
    client, inbox: Path
) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    assert client.post(f"{PRODUCTS}/{seeded.product_id}/approve").status_code == 200
    ids = active_photo_ids(client, seeded.product_id)

    rotated = client.post(
        f"{PRODUCTS}/{seeded.product_id}/photos/{ids[0]}/rotate", json={"degrees": 90}
    )
    assert rotated.status_code == 200, rotated.text
    deleted = client.delete(f"{PRODUCTS}/{seeded.product_id}/photos/{ids[0]}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["unapproved"] is False
    assert detail(client, seeded.product_id)["status"] == "APPROVED"


# --------------------------------------------------------------------------- #
# Locking
# --------------------------------------------------------------------------- #
LOCKED_STATUSES = [
    ProductStatus.PUBLISHING,
    ProductStatus.PUBLISHED,
    ProductStatus.SOLD,
    ProductStatus.ENDED,
    ProductStatus.ARCHIVED,
]


@pytest.mark.parametrize("status", LOCKED_STATUSES)
def test_photo_mutations_are_locked_once_published(
    client, inbox: Path, status: ProductStatus
) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    ids = active_photo_ids(client, seeded.product_id)
    _set_status(seeded.product_id, status)

    calls = [
        client.post(
            f"{PRODUCTS}/{seeded.product_id}/photos/{ids[0]}/rotate", json={"degrees": 90}
        ),
        client.post(
            f"{PRODUCTS}/{seeded.product_id}/photos/{ids[0]}/crop",
            json={"x": 0, "y": 0, "width": 100, "height": 100},
        ),
        client.delete(f"{PRODUCTS}/{seeded.product_id}/photos/{ids[0]}"),
        client.put(
            f"{PRODUCTS}/{seeded.product_id}/photos/order", json={"photo_ids": list(reversed(ids))}
        ),
        client.post(f"{PRODUCTS}/{seeded.product_id}/photos/{ids[0]}/exclude"),
    ]
    for response in calls:
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "PRODUCT_PHOTOS_LOCKED"

    # Service-level guard covers restore too (the label stays excluded, so use a listing shot
    # that is already excluded).
    with session_scope() as db:
        first = db.get(Photo, ids[0])
        assert first is not None
        first.status = PhotoStatus.EXCLUDED
    with session_scope() as db:
        with pytest.raises(ConflictError) as locked:
            listing_service.restore_photo(db, seeded.product_id, ids[0])
        assert locked.value.code == "PRODUCT_PHOTOS_LOCKED"
    assert _photo_row(ids[0]).revision == 0


@pytest.mark.parametrize(
    "status", [ProductStatus.DRAFT, ProductStatus.APPROVED, ProductStatus.PUBLISH_FAILED]
)
def test_photo_mutations_allowed_on_editable_statuses(
    client, inbox: Path, status: ProductStatus
) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    ids = active_photo_ids(client, seeded.product_id)
    _set_status(seeded.product_id, status)

    rotated = client.post(
        f"{PRODUCTS}/{seeded.product_id}/photos/{ids[0]}/rotate", json={"degrees": 180}
    )

    assert rotated.status_code == 200, rotated.text
    assert _photo_row(ids[0]).revision == 1


# --------------------------------------------------------------------------- #
# Ordering shared by AI + mapper, and revision-aware R2 keys
# --------------------------------------------------------------------------- #
def test_usable_photos_follow_sort_order_and_skip_the_label(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    ids = active_photo_ids(client, seeded.product_id)
    listing_service.reorder_photos(db_session, seeded.product_id, list(reversed(ids)))
    db_session.commit()

    product = listing_service.get_product(db_session, seeded.product_id)
    photos = ai_service.usable_photos(db_session, product)

    assert [photo.id for photo in photos] == list(reversed(ids))
    assert all(not photo.is_qr_boundary for photo in photos)


def test_edited_photo_gets_a_new_ai_input_hash(client, inbox: Path, db_session: Session) -> None:
    seeded = make_product(client, inbox, extra_photos=1)
    product = listing_service.get_product(db_session, seeded.product_id)
    before = ai_service.usable_photos(db_session, product)
    assert before

    listing_service.rotate_photo(db_session, seeded.product_id, before[0].id, 90)
    db_session.commit()

    after = ai_service.usable_photos(db_session, product)
    assert after[0].revision == 1
    assert f"{after[0].sha256}:1" != f"{before[0].sha256}:0"


def test_publisher_photo_key_carries_the_revision(client, inbox: Path, db_session: Session) -> None:
    seeded = make_product(client, inbox)
    photo = db_session.get(Photo, _first_active_photo(client, seeded.product_id))
    product = listing_service.get_product(db_session, seeded.product_id)
    assert photo is not None
    settings = image_service.get_settings()

    original = ebay.publisher.photo_key(product, photo, settings)
    stem = Path(photo.stored_path).stem
    assert original.endswith(f"/{stem}.jpg")

    listing_service.rotate_photo(db_session, seeded.product_id, photo.id, 90)
    db_session.commit()

    edited = ebay.publisher.photo_key(product, photo, settings)
    assert edited.endswith(f"/{stem}-r1.jpg")
    assert edited != original
