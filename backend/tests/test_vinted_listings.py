"""HTTP contract for the Stage 2A listing bridge: local drafts → Dotb **pending** items.

Every test drives ``/api/v1/vinted/listings`` through the real app with the fake Dotb behind
``vinted_client_dependency``. The rule the whole module asserts is the Stage 2A one: the
bridge may ``POST /items``, ``PATCH /items/{id}``, ``DELETE /items/{id}`` and append photos, and
it must **never** send ``POST /items/{id}/schedule`` — so a pushed draft always comes back with
``vinted_id: null``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from app.api.deps import settings_dependency, vinted_client_dependency
from app.core.paths import get_data_paths
from app.db.base import session_scope
from app.db.enums import PhotoStatus, VintedListingStatus
from app.models.photo import Photo
from app.models.vinted import VintedListing
from app.services.vinted.taxonomy import reset_taxonomy_cache
from sqlalchemy import func, select

from vinted_factory import (
    ACCOUNT_ID,
    API_PREFIX,
    BRAND_ID,
    CATALOG_ID,
    CATALOG_OPTIONS_ID,
    COLOR_ID,
    ITEM_ID,
    FakeDotb,
    brand_payload,
    make_vinted_client,
    make_vinted_settings,
    seed_product,
)

VINTED = "/api/v1/vinted"
LISTINGS = f"{VINTED}/listings"
ITEMS = f"{API_PREFIX}/items"


@dataclass
class Stage2A:
    """The app wired to a fake Dotb with the write gate open, one account and one product."""

    client: Any
    fake: FakeDotb
    product_id: int
    settings: Any

    # --- wiring ----------------------------------------------------------- #
    def reconfigure(self, **overrides: Any) -> None:
        """Swap the settings (a closed gate, a missing token …) and re-wire the overrides."""
        self.settings = make_vinted_settings(**overrides)
        self._wire()

    def _wire(self) -> None:
        settings = self.settings
        overrides = self.client.app.dependency_overrides
        overrides[settings_dependency] = lambda: settings
        overrides[vinted_client_dependency] = lambda: make_vinted_client(self.fake, settings)

    # --- shortcuts -------------------------------------------------------- #
    def opt_in(self, dotb_account_id: str = ACCOUNT_ID) -> dict[str, Any]:
        response = self.client.put(
            f"{VINTED}/selling-account",
            json={"dotb_account_id": dotb_account_id, "is_selling": True, "is_default": True},
        )
        assert response.status_code == 200, response.text
        return response.json()

    def draft(self, **body: Any) -> dict[str, Any]:
        body.setdefault("product_id", self.product_id)
        response = self.client.post(LISTINGS, json=body)
        assert response.status_code == 201, response.text
        return response.json()

    def push(self, listing_id: int) -> dict[str, Any]:
        response = self.client.post(f"{LISTINGS}/{listing_id}/push")
        assert response.status_code == 200, response.text
        return response.json()

    def read(self, listing_id: int) -> dict[str, Any]:
        response = self.client.get(f"{LISTINGS}/{listing_id}")
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture
def stage2a(client) -> Iterator[Stage2A]:
    """One mirrored Vinted account (via a sync) plus a seeding product; Dotb writes allowed."""
    fake = FakeDotb()
    env = Stage2A(
        client=client,
        fake=fake,
        product_id=seed_product("SKU-0001"),
        settings=make_vinted_settings(vinted_write_enabled=True),
    )
    env._wire()
    try:
        # The mirror sync is the only way an account row appears (a sync never opts it in).
        assert client.post(f"{VINTED}/sync").status_code == 200
        fake.requests.clear()
        yield env
    finally:
        overrides = client.app.dependency_overrides
        overrides.pop(settings_dependency, None)
        overrides.pop(vinted_client_dependency, None)


def _seed_photo(
    product_id: int,
    filename: str = "jacket.jpg",
    *,
    sort_index: int = 0,
    content: bytes = b"jpeg-bytes",
) -> int:
    """One ingested product photo **with its processed file on disk** (what the uploader reads)."""
    stored_path = f"SKU-0001/{filename}"
    path = get_data_paths().processed / stored_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    with session_scope() as db:
        photo = Photo(
            product_id=product_id,
            status=PhotoStatus.INGESTED,
            original_path=f"inbox/{filename}",
            stored_path=stored_path,
            filename=filename,
            sha256=hashlib.sha256(f"{filename}:{len(content)}".encode()).hexdigest(),
            file_size_bytes=len(content),
            sort_index=sort_index,
            is_primary=sort_index == 0,
        )
        db.add(photo)
        db.flush()
        return int(photo.id)


def _listing_rows() -> list[VintedListing]:
    with session_scope() as db:
        return list(db.scalars(select(VintedListing).order_by(VintedListing.id)))


def _listing_count() -> int:
    with session_scope() as db:
        return int(db.scalar(select(func.count()).select_from(VintedListing)) or 0)


def _force_on_vinted(listing_id: int, *, vinted_id: int = 987_654_321) -> None:
    """Pretend Dotb imported the item (only a schedule could do that — Stage 2B)."""
    with session_scope() as db:
        listing = db.get(VintedListing, listing_id)
        assert listing is not None
        listing.vinted_id = vinted_id
        listing.status = VintedListingStatus.LIVE
        listing.dotb_item_status = "imported"


def _force_schedule(listing_id: int, *, schedule_id: str = "sched-0001") -> None:
    """Pretend a publish is queued for this row (Stage 2B writes ``schedule_id``)."""
    with session_scope() as db:
        listing = db.get(VintedListing, listing_id)
        assert listing is not None
        listing.schedule_id = schedule_id
        listing.status = VintedListingStatus.SCHEDULED


# --------------------------------------------------------------------------- #
# drafts: local rows, 0 Dotb calls
# --------------------------------------------------------------------------- #
def test_a_new_listing_is_a_local_draft_prefilled_from_the_product(stage2a: Stage2A) -> None:
    listing = stage2a.draft()

    assert listing["status"] == "LOCAL"
    assert listing["source"] == "LOCAL"
    assert listing["sku_code"] == "SKU-0001"
    assert listing["title"] == "Seeded product"
    assert listing["description"] == "A seeded product for the Vinted tests."
    assert listing["price_cents"] == 3_500
    assert listing["purchase_price_cents"] == 1_200
    assert listing["currency"] == "GBP"
    assert listing["dotb_item_id"] is None
    assert listing["vinted_id"] is None
    assert listing["editable"] is True
    assert listing["attempts"] == 0
    assert listing["photos"] == []
    assert listing["photos_synced"] == 0
    # A draft is local: not a single request left the machine.
    assert stage2a.fake.requests == []


def test_the_create_body_overrides_the_prefill(stage2a: Stage2A) -> None:
    listing = stage2a.draft(
        title="Levi's 501 denim jacket",
        description="Worn twice, no flaws at all.",
        price="39.90",
        catalog_id=1234,
        brand_text="Levi's",
        status_id=2,
        size_id=7,
        package_size_id=1,
        color_ids=[11],
        item_attributes=[{"code": "jacket_type", "ids": [9]}],
        location="Bin A4",
        purchase_price_cents=900,
    )

    assert listing["title"] == "Levi's 501 denim jacket"
    assert listing["description"] == "Worn twice, no flaws at all."
    # A decimal string is parsed into the integer cents the row stores.
    assert listing["price_cents"] == 3_990
    assert listing["purchase_price_cents"] == 900
    assert listing["catalog_id"] == 1234
    assert listing["brand_text"] == "Levi's"
    assert listing["status_id"] == 2
    assert listing["size_id"] == 7
    assert listing["package_size_id"] == 1
    assert listing["color_ids"] == [11]
    assert listing["item_attributes"] == [{"code": "jacket_type", "ids": [9]}]
    assert listing["location"] == "Bin A4"
    assert stage2a.fake.requests == []


def test_a_second_listing_for_the_same_product_is_a_409(stage2a: Stage2A) -> None:
    first = stage2a.draft()

    response = stage2a.client.post(LISTINGS, json={"product_id": stage2a.product_id})

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "VINTED_LISTING_EXISTS"
    assert error["details"]["listing_id"] == first["id"]
    assert _listing_count() == 1
    assert stage2a.fake.requests == []


def test_the_listing_list_filters_by_status_product_and_search(stage2a: Stage2A) -> None:
    other_product_id = seed_product("SKU-0002", sequence=2)
    denim = stage2a.draft(title="Denim jacket", catalog_id=1234)
    boots = stage2a.draft(product_id=other_product_id, title="Leather boots", catalog_id=1234)

    page = stage2a.client.get(LISTINGS)
    assert page.status_code == 200, page.text
    assert page.json()["total"] == 2
    assert [row["id"] for row in page.json()["items"]] == [boots["id"], denim["id"]]

    local = stage2a.client.get(LISTINGS, params={"status": "local"})
    assert local.json()["total"] == 2
    pending = stage2a.client.get(LISTINGS, params={"status": "PENDING"})
    assert pending.json()["total"] == 0

    by_product = stage2a.client.get(LISTINGS, params={"product_id": other_product_id})
    assert [row["id"] for row in by_product.json()["items"]] == [boots["id"]]

    by_search = stage2a.client.get(LISTINGS, params={"q": "denim"})
    assert [row["id"] for row in by_search.json()["items"]] == [denim["id"]]

    paged = stage2a.client.get(LISTINGS, params={"limit": 1, "offset": 1})
    assert paged.json()["total"] == 2
    assert paged.json()["limit"] == 1
    assert paged.json()["offset"] == 1
    assert [row["id"] for row in paged.json()["items"]] == [denim["id"]]

    unknown = stage2a.client.get(LISTINGS, params={"status": "NOT_A_STATUS"})
    assert unknown.status_code == 422
    assert stage2a.fake.requests == []


def test_a_patch_edits_the_draft_locally_and_never_calls_dotb(stage2a: Stage2A) -> None:
    listing = stage2a.draft()

    response = stage2a.client.patch(
        f"{LISTINGS}/{listing['id']}",
        json={"title": "Denim jacket", "price_cents": 2_500, "catalog_id": 1234},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["title"] == "Denim jacket"
    assert body["price_cents"] == 2_500
    assert body["catalog_id"] == 1234
    # Only the keys sent changed: the prefill survives.
    assert body["description"] == "A seeded product for the Vinted tests."
    assert body["sku_code"] == "SKU-0001"
    # Stored, not just echoed back.
    assert stage2a.read(listing["id"])["title"] == "Denim jacket"
    assert stage2a.fake.requests == []


def test_a_patch_validates_the_title_description_and_price(stage2a: Stage2A) -> None:
    listing = stage2a.draft(title="Denim jacket")
    url = f"{LISTINGS}/{listing['id']}"

    all_caps = stage2a.client.patch(url, json={"title": "VINTAGE DENIM JACKET FOR SALE"})
    assert all_caps.status_code == 422
    assert all_caps.json()["error"]["code"] == "VINTED_ITEM_INVALID"
    assert all_caps.json()["error"]["details"]["field"] == "title"

    too_short = stage2a.client.patch(url, json={"title": "it"})
    assert too_short.status_code == 422
    assert too_short.json()["error"]["details"]["field"] == "title"

    short_description = stage2a.client.patch(url, json={"description": "ok"})
    assert short_description.status_code == 422
    assert short_description.json()["error"]["details"]["field"] == "description"

    negative_price = stage2a.client.patch(url, json={"price_cents": -1})
    assert negative_price.status_code == 422
    assert negative_price.json()["error"]["details"]["field"] == "price"

    big_parcel = stage2a.client.patch(
        url,
        json={"parcel": {"dimensions": {"height": 5, "length": 130, "width": 20}, "weight": 1}},
    )
    assert big_parcel.status_code == 422
    assert big_parcel.json()["error"]["details"]["field"] == "parcel"

    unknown_field = stage2a.client.patch(url, json={"not_a_field": 1})
    assert unknown_field.status_code == 422

    unknown_listing = stage2a.client.patch(f"{LISTINGS}/999999", json={"title": "Denim jacket"})
    assert unknown_listing.status_code == 404
    assert unknown_listing.json()["error"]["code"] == "NOT_FOUND"

    # None of the refusals wrote anything.
    stored = stage2a.read(listing["id"])
    assert stored["title"] == "Denim jacket"
    assert stored["description"] == "A seeded product for the Vinted tests."
    assert stored["price_cents"] == 3_500
    assert stage2a.fake.requests == []


def test_a_listing_with_a_vinted_id_can_no_longer_be_edited(stage2a: Stage2A) -> None:
    listing = stage2a.draft(title="Denim jacket")
    _force_on_vinted(listing["id"], vinted_id=987654321)

    response = stage2a.client.patch(f"{LISTINGS}/{listing['id']}", json={"title": "New title"})

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "VINTED_ITEM_NOT_EDITABLE"
    assert error["details"]["reason"] == "pushed_to_vinted"
    assert error["details"]["vinted_id"] == 987654321
    assert stage2a.read(listing["id"])["editable"] is False
    assert stage2a.read(listing["id"])["title"] == "Denim jacket"


def test_deleting_a_local_draft_spends_no_dotb_call(stage2a: Stage2A) -> None:
    listing = stage2a.draft()

    response = stage2a.client.delete(f"{LISTINGS}/{listing['id']}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["listing_id"] == listing["id"]
    assert body["dotb_item_id"] is None
    assert body["deleted_on_dotb"] is False
    assert body["dotb_calls"] == 0
    assert stage2a.fake.requests == []
    assert stage2a.client.get(f"{LISTINGS}/{listing['id']}").status_code == 404
    assert _listing_count() == 0


# --------------------------------------------------------------------------- #
# the payload preview: exactly what a push would send, 0 Dotb calls
# --------------------------------------------------------------------------- #
def test_the_payload_preview_needs_a_selling_account_and_spends_nothing(
    stage2a: Stage2A,
) -> None:
    listing = stage2a.draft(catalog_id=1234)
    url = f"{LISTINGS}/{listing['id']}/payload"

    missing = stage2a.client.get(url)
    assert missing.status_code == 409
    assert missing.json()["error"]["code"] == "VINTED_SELLING_ACCOUNT_MISSING"

    stage2a.opt_in()
    preview = stage2a.client.get(url)

    assert preview.status_code == 200, preview.text
    assert preview.json()["listing_id"] == listing["id"]
    assert preview.json()["payload"]["vinted_account_id"] == ACCOUNT_ID
    assert stage2a.fake.requests == []


def test_the_preview_is_the_exact_post_items_body(stage2a: Stage2A) -> None:
    stage2a.opt_in()
    listing = stage2a.draft(
        title="Levi's 501 denim jacket",
        description="Worn twice, no flaws at all.",
        price="39.90",
        catalog_id=1234,
        brand_text="Levi's",
        status_id=2,
        size_id=7,
        color_ids=[11],
        item_attributes=[{"code": "jacket_type", "ids": [9]}],
        parcel={"dimensions": {"height": 5, "length": 30, "width": 20}, "weight": 0.4},
        location="Bin A4",
    )

    response = stage2a.client.get(f"{LISTINGS}/{listing['id']}/payload")

    assert response.status_code == 200, response.text
    payload = response.json()["payload"]
    assert payload["vinted_account_id"] == ACCOUNT_ID
    assert payload["title"] == "Levi's 501 denim jacket"
    assert payload["description"] == "Worn twice, no flaws at all."
    assert payload["price"] == "39.90"
    assert payload["purchase_price"] == "12.00"
    assert payload["currency"] == "GBP"
    assert payload["catalog_id"] == 1234
    assert payload["brand"] == "Levi's"
    # Dotb refuses a body carrying both, so the free text wins and brand_id is dropped.
    assert "brand_id" not in payload
    assert payload["status_id"] == 2
    assert payload["size_id"] == 7
    assert payload["color_ids"] == [11]
    assert payload["item_attributes"] == [{"code": "jacket_type", "ids": [9]}]
    assert payload["parcel"] == {
        "dimensions": {"height": 5.0, "length": 30.0, "width": 20.0},
        "weight": 0.4,
    }
    assert payload["sku"] == "SKU-0001"
    assert payload["location"] == "Bin A4"
    # Everything unset is omitted rather than sent as null.
    assert "package_size_id" not in payload
    assert "model" not in payload
    assert "isbn" not in payload
    assert stage2a.fake.requests == []


def test_the_preview_refuses_a_draft_that_is_missing_a_catalog(stage2a: Stage2A) -> None:
    stage2a.opt_in()
    listing = stage2a.draft()

    response = stage2a.client.get(f"{LISTINGS}/{listing['id']}/payload")

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VINTED_ITEM_INVALID"
    assert error["details"]["field"] == "catalog_id"
    assert stage2a.fake.requests == []


# --------------------------------------------------------------------------- #
# the push: one Dotb pending item, never a schedule
# --------------------------------------------------------------------------- #
def test_push_creates_one_pending_item_and_never_schedules(stage2a: Stage2A) -> None:
    stage2a.opt_in()
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)

    response = stage2a.client.post(f"{LISTINGS}/{listing['id']}/push")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] is True
    assert body["dotb_item_id"] == ITEM_ID
    assert body["dotb_calls"] == 1
    assert body["photos_uploaded"] == 0
    assert body["photos_total"] == 0

    pushed = body["listing"]
    assert pushed["status"] == "PENDING"
    assert pushed["dotb_item_id"] == ITEM_ID
    assert pushed["dotb_account_id"] == ACCOUNT_ID
    assert pushed["dotb_item_status"] == "pending"
    # Still a Dotb pending item: no Vinted id, no schedule, still editable.
    assert pushed["vinted_id"] is None
    assert pushed["schedule_id"] is None
    assert pushed["published_at"] is None
    assert pushed["editable"] is True
    assert pushed["attempts"] == 1
    assert pushed["last_error"] is None

    # The only requests were the item create: no schedule, no publish.
    assert [request.method for request in stage2a.fake.requests] == ["POST"]
    assert stage2a.fake.paths() == [f"{API_PREFIX}/items"]
    sent = stage2a.fake.find("POST", f"{API_PREFIX}/items")[0].json_body()
    assert sent["vinted_account_id"] == ACCOUNT_ID
    assert sent["title"] == "Denim jacket"
    assert sent["price"] == "35.00"
    assert sent["catalog_id"] == 1234
    assert "publish" not in sent and "scheduled_at" not in sent


def test_a_second_push_patches_the_same_item_instead_of_creating_a_second(
    stage2a: Stage2A,
) -> None:
    stage2a.opt_in()
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)
    first = stage2a.push(listing["id"])
    stage2a.client.patch(f"{LISTINGS}/{listing['id']}", json={"title": "Levi's denim jacket"})

    second = stage2a.push(listing["id"])

    assert first["created"] is True
    assert second["created"] is False
    assert second["dotb_item_id"] == ITEM_ID
    assert second["dotb_calls"] == 1
    assert second["listing"]["attempts"] == 2
    assert second["listing"]["status"] == "PENDING"
    # One item in Dotb, patched — never a duplicate and never a schedule call.
    assert stage2a.fake.items_created == 1
    assert list(stage2a.fake.items) == [ITEM_ID]
    assert len(stage2a.fake.find("PATCH", f"{API_PREFIX}/items/{ITEM_ID}")) == 1
    assert stage2a.fake.paths() == [f"{API_PREFIX}/items", f"{API_PREFIX}/items/{ITEM_ID}"]
    patched = stage2a.fake.find("PATCH", f"{API_PREFIX}/items/{ITEM_ID}")[0].json_body()
    assert patched["title"] == "Levi's denim jacket"
    assert stage2a.fake.items[ITEM_ID]["title"] == "Levi's denim jacket"


def test_a_push_with_the_write_gate_shut_is_a_409_and_reaches_nothing(
    stage2a: Stage2A,
) -> None:
    stage2a.opt_in()
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)
    stage2a.reconfigure(vinted_write_enabled=False)

    response = stage2a.client.post(f"{LISTINGS}/{listing['id']}/push")

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "VINTED_WRITE_DISABLED"
    assert error["details"]["gate"] == "write"
    assert error["details"]["write_enabled"] is False
    # Refused before the transport was touched: no request, no item id, still local.
    assert stage2a.fake.requests == []
    stored = stage2a.read(listing["id"])
    assert stored["status"] == "LOCAL"
    assert stored["dotb_item_id"] is None
    # A shut env gate is configuration, not Dotb refusing the listing: no error on the row.
    assert stored["last_error"] is None
    assert stored["attempts"] == 0


def test_a_push_without_a_selling_account_is_a_409(stage2a: Stage2A) -> None:
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)

    response = stage2a.client.post(f"{LISTINGS}/{listing['id']}/push")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "VINTED_SELLING_ACCOUNT_MISSING"
    assert stage2a.fake.requests == []
    assert stage2a.read(listing["id"])["status"] == "LOCAL"


def test_an_invalid_draft_is_refused_before_dotb_is_called(stage2a: Stage2A) -> None:
    stage2a.opt_in()
    listing = stage2a.draft(title="Denim jacket", price_cents=0, catalog_id=1234)

    response = stage2a.client.post(f"{LISTINGS}/{listing['id']}/push")

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VINTED_ITEM_INVALID"
    assert error["details"]["field"] == "price"
    assert stage2a.fake.requests == []


# --------------------------------------------------------------------------- #
# photos: append-only multipart uploads, one call each
# --------------------------------------------------------------------------- #
def test_push_uploads_every_photo_and_a_later_call_tops_the_set_up(
    stage2a: Stage2A,
) -> None:
    stage2a.opt_in()
    _seed_photo(stage2a.product_id, "front.jpg", sort_index=0)
    _seed_photo(stage2a.product_id, "back.png", sort_index=1)
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)

    # The editor shows the ordered photo set before anything is uploaded.
    assert [row["filename"] for row in listing["photos"]] == ["front.jpg", "back.png"]
    assert [row["uploaded"] for row in listing["photos"]] == [False, False]
    assert [row["missing_on_disk"] for row in listing["photos"]] == [False, False]

    pushed = stage2a.push(listing["id"])

    assert pushed["photos_uploaded"] == 2
    assert pushed["photos_total"] == 2
    assert pushed["dotb_calls"] == 3  # one create + two photos
    assert pushed["listing"]["photos_synced"] == 2
    assert [row["uploaded"] for row in pushed["listing"]["photos"]] == [True, True]
    assert [row["filename"] for row in pushed["listing"]["dotb_photos"]] == [
        "front.jpg",
        "back.png",
    ]
    uploads = stage2a.fake.find("POST", f"{API_PREFIX}/items/{ITEM_ID}/photos")
    assert len(uploads) == 2
    assert uploads[0].header("content-type").startswith("multipart/form-data")
    assert 'filename="front.jpg"' in uploads[0].body_text()
    assert 'filename="back.png"' in uploads[1].body_text()

    # A third photo appears on the product: only that one is sent.
    _seed_photo(stage2a.product_id, "detail.webp", sort_index=2)
    topped = stage2a.client.post(f"{LISTINGS}/{listing['id']}/photos")

    assert topped.status_code == 200, topped.text
    body = topped.json()
    assert body["created"] is False
    assert body["photos_uploaded"] == 1
    assert body["photos_total"] == 3
    assert body["dotb_calls"] == 1
    assert [row["filename"] for row in body["listing"]["dotb_photos"]] == [
        "front.jpg",
        "back.png",
        "detail.webp",
    ]

    # Nothing new: the route answers 200 and spends no call.
    calls_before = stage2a.fake.calls()
    again = stage2a.client.post(f"{LISTINGS}/{listing['id']}/photos")
    assert again.status_code == 200, again.text
    assert again.json()["photos_uploaded"] == 0
    assert again.json()["dotb_calls"] == 0
    assert stage2a.fake.calls() == calls_before


def test_a_photo_upload_without_a_dotb_item_is_refused(stage2a: Stage2A) -> None:
    _seed_photo(stage2a.product_id)
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)

    response = stage2a.client.post(f"{LISTINGS}/{listing['id']}/photos")

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VINTED_ITEM_INVALID"
    assert error["details"]["field"] == "dotb_item_id"
    assert stage2a.fake.requests == []


def test_a_refused_photo_is_a_422_and_the_item_id_survives(stage2a: Stage2A) -> None:
    stage2a.opt_in()
    _seed_photo(stage2a.product_id, "scan.gif")
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)

    response = stage2a.client.post(f"{LISTINGS}/{listing['id']}/push")

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VINTED_PHOTO_REJECTED"
    assert error["details"]["reason"] == "unsupported_type"
    assert error["details"]["filename"] == "scan.gif"
    # The item exists in Dotb and its id was committed, so a retry PATCHes instead of
    # creating a duplicate.
    stored = stage2a.read(listing["id"])
    assert stored["dotb_item_id"] == ITEM_ID
    assert stored["status"] == "PENDING"
    assert stored["photos_synced"] == 0
    assert stored["last_error"] is not None
    assert "scan.gif" in stored["last_error"]
    assert stage2a.fake.calls() == 1


def test_a_dotb_refusal_while_pushing_keeps_the_reason_on_the_row(stage2a: Stage2A) -> None:
    stage2a.opt_in()
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)
    stage2a.fake.fail("POST", ITEMS, status=500, message="Dotb down")

    response = stage2a.client.post(f"{LISTINGS}/{listing['id']}/push")

    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "DOTB_API_ERROR"
    stored = stage2a.read(listing["id"])
    # Nothing was created in Dotb, so the row stays the local draft it was …
    assert stored["status"] == "LOCAL"
    assert stored["dotb_item_id"] is None
    # … and the reason Dotb gave is committed, not just flushed away when the request failed.
    assert stored["last_error"] is not None
    assert "HTTP 500" in stored["last_error"]


def test_a_photo_over_eight_megabytes_is_refused_before_the_call(stage2a: Stage2A) -> None:
    stage2a.opt_in()
    _seed_photo(stage2a.product_id, "huge.jpg", content=b"x" * (8 * 1024 * 1024 + 1))
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)

    response = stage2a.client.post(f"{LISTINGS}/{listing['id']}/push")

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VINTED_PHOTO_REJECTED"
    assert error["details"]["reason"] == "too_large"
    assert error["details"]["size_bytes"] == 8 * 1024 * 1024 + 1
    # The item create went through; the photo call never did.
    assert stage2a.fake.paths() == [f"{API_PREFIX}/items"]


def test_a_photo_missing_from_disk_is_a_422(stage2a: Stage2A) -> None:
    stage2a.opt_in()
    _seed_photo(stage2a.product_id, "gone.jpg")
    (get_data_paths().processed / "SKU-0001/gone.jpg").unlink()
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)

    assert listing["photos"][0]["missing_on_disk"] is True
    response = stage2a.client.post(f"{LISTINGS}/{listing['id']}/push")

    assert response.status_code == 422
    assert response.json()["error"]["details"]["reason"] == "missing_file"
    assert stage2a.fake.paths() == [f"{API_PREFIX}/items"]


# --------------------------------------------------------------------------- #
# delete: the Dotb pending item goes first, the row second
# --------------------------------------------------------------------------- #
def test_deleting_a_pushed_draft_deletes_the_dotb_pending_item_first(
    stage2a: Stage2A,
) -> None:
    stage2a.opt_in()
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)
    stage2a.push(listing["id"])
    stage2a.fake.requests.clear()

    response = stage2a.client.delete(f"{LISTINGS}/{listing['id']}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["listing_id"] == listing["id"]
    assert body["dotb_item_id"] == ITEM_ID
    assert body["deleted_on_dotb"] is True
    assert body["dotb_calls"] == 1
    # One DELETE, of the item — no schedule call, and the fake no longer holds it.
    assert [(row.method, row.path) for row in stage2a.fake.requests] == [
        ("DELETE", f"{API_PREFIX}/items/{ITEM_ID}")
    ]
    assert stage2a.fake.items == {}
    assert _listing_count() == 0
    assert stage2a.client.get(f"{LISTINGS}/{listing['id']}").status_code == 404


@pytest.mark.parametrize("forced", ["on_vinted", "scheduled"])
def test_a_listing_past_the_pending_stage_cannot_be_deleted_or_edited(
    stage2a: Stage2A, forced: str
) -> None:
    listing = stage2a.draft(title="Denim jacket", catalog_id=1234)
    if forced == "on_vinted":
        _force_on_vinted(listing["id"])
    else:
        _force_schedule(listing["id"])

    deleted = stage2a.client.delete(f"{LISTINGS}/{listing['id']}")
    edited = stage2a.client.patch(f"{LISTINGS}/{listing['id']}", json={"title": "New title"})

    for response in (deleted, edited):
        assert response.status_code == 409
        error = response.json()["error"]
        assert error["code"] == "VINTED_ITEM_NOT_EDITABLE"
        assert error["details"]["reason"] == (
            "pushed_to_vinted" if forced == "on_vinted" else "scheduled"
        )
    # The row is still there, untouched, and nothing was sent to Dotb.
    assert _listing_count() == 1
    assert stage2a.read(listing["id"])["title"] == "Denim jacket"
    assert stage2a.fake.requests == []


# --------------------------------------------------------------------------- #
# the settings document and the selling-account lock
# --------------------------------------------------------------------------- #
def test_the_listing_settings_round_trip_and_normalise_uk(stage2a: Stage2A) -> None:
    defaults = stage2a.client.get(f"{VINTED}/listing-settings")

    assert defaults.status_code == 200, defaults.text
    body = defaults.json()
    assert body["country"] == "GB"
    assert body["currency"] == "GBP"
    assert body["max_photos"] == 20
    assert body["title_max_chars"] == 100
    assert body["description_max_chars"] == 2000
    assert body["document"]["publish_timezone"] == "Europe/London"
    assert body["document"]["publish_spacing_min_minutes"] == 8
    assert body["document"]["publish_spacing_max_minutes"] == 25

    updated = stage2a.client.put(
        f"{VINTED}/listing-settings",
        json={
            "country": "uk",
            "max_photos": 12,
            "publish_spacing_min_minutes": 10,
            "publish_window_start_hour": 9,
        },
    )

    assert updated.status_code == 200, updated.text
    saved = updated.json()
    assert saved["country"] == "GB"
    assert saved["currency"] == "GBP"
    assert saved["max_photos"] == 12
    assert saved["document"]["publish_spacing_min_minutes"] == 10
    assert saved["document"]["publish_window_start_hour"] == 9
    # Stored, and the untouched keys kept their seeded values.
    reread = stage2a.client.get(f"{VINTED}/listing-settings").json()
    assert reread["max_photos"] == 12
    assert reread["document"]["publish_spacing_max_minutes"] == 25
    assert reread["document"]["publish_timezone"] == "Europe/London"
    assert stage2a.fake.requests == []


def test_out_of_range_settings_are_422(stage2a: Stage2A) -> None:
    url = f"{VINTED}/listing-settings"

    too_many_photos = stage2a.client.put(url, json={"max_photos": 21})
    assert too_many_photos.status_code == 422

    bad_hour = stage2a.client.put(url, json={"publish_window_end_hour": 25})
    assert bad_hour.status_code == 422

    unknown_timezone = stage2a.client.put(url, json={"publish_timezone": "Mars/Olympus"})
    assert unknown_timezone.status_code == 422

    unknown_key = stage2a.client.put(url, json={"nope": 1})
    assert unknown_key.status_code == 422

    # A refused timezone is not stored: the seeded default is still in force.
    assert stage2a.client.get(url).json()["document"]["publish_timezone"] == "Europe/London"


# --------------------------------------------------------------------------- #
# the selling-account lock
# --------------------------------------------------------------------------- #
def test_the_selling_account_lock_is_opt_in_only(stage2a: Stage2A) -> None:
    listed = stage2a.client.get(f"{VINTED}/selling-account")

    assert listed.status_code == 200, listed.text
    before = listed.json()
    assert before["configured"] is False
    assert before["selling_account_id"] is None
    assert before["country"] == "GB"
    assert before["currency"] == "GBP"
    assert [row["dotb_account_id"] for row in before["items"]] == [ACCOUNT_ID]
    # The sync mirrored the account but never opted it in.
    assert before["items"][0]["is_selling"] is False
    assert before["items"][0]["is_default_selling"] is False
    assert stage2a.fake.requests == []

    opted_in = stage2a.opt_in()

    assert opted_in["configured"] is True
    assert opted_in["selling_account_id"] == ACCOUNT_ID
    assert opted_in["items"][0]["is_selling"] is True
    assert opted_in["items"][0]["is_default_selling"] is True

    opted_out = stage2a.client.put(
        f"{VINTED}/selling-account",
        json={"dotb_account_id": ACCOUNT_ID, "is_selling": False, "is_default": False},
    )

    assert opted_out.status_code == 200, opted_out.text
    assert opted_out.json()["configured"] is False
    assert opted_out.json()["selling_account_id"] is None
    assert opted_out.json()["items"][0]["is_selling"] is False
    assert opted_out.json()["items"][0]["is_default_selling"] is False
    # A sync would not undo the opt-out either: opting in is the only writer.
    assert stage2a.client.post(f"{VINTED}/sync").status_code == 200
    assert stage2a.client.get(f"{VINTED}/selling-account").json()["configured"] is False


def test_opting_in_an_unknown_account_is_a_404(stage2a: Stage2A) -> None:
    response = stage2a.client.put(f"{VINTED}/selling-account", json={"dotb_account_id": "nope"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"
    assert (
        stage2a.client.get(f"{VINTED}/listing-settings").json()["document"]["selling_account_id"]
        is None
    )


# --------------------------------------------------------------------------- #
# the one-hour taxonomy cache
# --------------------------------------------------------------------------- #
def test_the_catalog_tree_is_fetched_once_and_then_cached(stage2a: Stage2A) -> None:
    url = f"{VINTED}/taxonomy/catalogs"

    first = stage2a.client.get(url)

    assert first.status_code == 200, first.text
    assert first.json()["cached"] is False
    assert first.json()["country"] == "GB"
    assert [row["id"] for row in first.json()["items"]] == [CATALOG_ID]
    assert [row["id"] for row in first.json()["items"][0]["children"]] == [CATALOG_OPTIONS_ID]
    assert stage2a.fake.paths() == [f"{API_PREFIX}/catalogs"]
    assert stage2a.fake.requests[0].query_one("country") == "GB"
    assert stage2a.fake.requests[0].query_one("depth") == "3"

    second = stage2a.client.get(url)
    assert second.json()["cached"] is True
    assert stage2a.fake.calls() == 1

    # ?country=uk is the same GB entry: normalised on the way in, still one call.
    aliased = stage2a.client.get(f"{url}?country=uk")
    assert aliased.json()["country"] == "GB"
    assert aliased.json()["cached"] is True
    assert stage2a.fake.calls() == 1

    # Another country (or depth) is a separate entry and costs its own call.
    elsewhere = stage2a.client.get(f"{url}?country=fr")
    assert elsewhere.json()["country"] == "FR"
    assert elsewhere.json()["cached"] is False
    assert stage2a.fake.calls() == 2

    deeper = stage2a.client.get(f"{url}?depth=6")
    assert deeper.json()["cached"] is False
    assert stage2a.fake.calls() == 3

    # Clearing the cache (a token change) spends one more call.
    reset_taxonomy_cache()
    cold = stage2a.client.get(url)
    assert cold.json()["cached"] is False
    assert stage2a.fake.calls() == 4
    assert stage2a.client.get(url).json()["cached"] is True
    assert stage2a.fake.calls() == 4


def test_catalog_options_carry_the_documented_defaults(stage2a: Stage2A) -> None:
    url = f"{VINTED}/taxonomy/catalogs/{CATALOG_ID}/options"

    first = stage2a.client.get(url)

    assert first.status_code == 200, first.text
    body = first.json()
    assert body["catalog_id"] == CATALOG_ID
    assert body["country"] == "GB"
    assert [row["id"] for row in body["conditions"]] == [6]
    assert [row["id"] for row in body["sizes"]] == [3]
    assert [row["id"] for row in body["package_sizes"]] == [2, 1]
    assert [row["code"] for row in body["item_attributes"]] == ["skirt_length"]
    assert body["parcel_measurements"]["limits"]["max_side_cm"] == 100
    # The ``standard: true`` package size is pre-picked for the form.
    assert body["defaults"] == {"package_size_id": 1}
    assert stage2a.fake.paths() == [f"{API_PREFIX}/catalogs/{CATALOG_ID}/options"]

    again = stage2a.client.get(url)
    assert again.json() == body
    assert stage2a.fake.calls() == 1


def test_brand_search_is_cached_per_query_and_a_blank_one_costs_nothing(
    stage2a: Stage2A,
) -> None:
    url = f"{VINTED}/taxonomy/brands"
    stage2a.fake.brands.extend(
        [brand_payload(id=11, title="Levi's Vintage"), brand_payload(id=12, title="Wrangler")]
    )

    blank = stage2a.client.get(url)
    assert blank.status_code == 200
    assert blank.json()["items"] == []
    assert blank.json()["q"] == ""
    assert stage2a.fake.requests == []

    found = stage2a.client.get(f"{url}?q=levi")
    assert found.status_code == 200, found.text
    assert found.json()["cached"] is False
    assert [row["id"] for row in found.json()["items"]] == [BRAND_ID, 11]
    assert stage2a.fake.requests[0].query_one("q") == "levi"

    # Same query in another case: cached, still one call.
    again = stage2a.client.get(f"{url}?q=LEVI")
    assert again.json()["cached"] is True
    assert [row["id"] for row in again.json()["items"]] == [BRAND_ID, 11]
    assert stage2a.fake.calls() == 1

    other = stage2a.client.get(f"{url}?q=wrangler")
    assert other.json()["cached"] is False
    assert [row["id"] for row in other.json()["items"]] == [12]
    assert stage2a.fake.calls() == 2


def test_colors_are_cached_per_country(stage2a: Stage2A) -> None:
    url = f"{VINTED}/taxonomy/colors"

    first = stage2a.client.get(url)

    assert first.status_code == 200, first.text
    assert first.json()["country"] == "GB"
    assert first.json()["items"][0]["id"] == COLOR_ID
    assert first.json()["items"][0]["title"] == "Black"
    assert stage2a.fake.requests[0].query_one("country") == "GB"

    assert stage2a.client.get(f"{url}?country=GB").json()["cached"] is True
    assert stage2a.fake.calls() == 1


# --------------------------------------------------------------------------- #
# an unknown listing id is a 404 on every per-listing route
# --------------------------------------------------------------------------- #
def test_every_per_listing_route_answers_404_for_an_unknown_id(stage2a: Stage2A) -> None:
    base = f"{LISTINGS}/999999"

    responses = {
        "read": stage2a.client.get(base),
        "patch": stage2a.client.patch(base, json={"title": "Denim jacket"}),
        "delete": stage2a.client.delete(base),
        "payload": stage2a.client.get(f"{base}/payload"),
        "push": stage2a.client.post(f"{base}/push"),
        "photos": stage2a.client.post(f"{base}/photos"),
    }

    for name, response in responses.items():
        assert response.status_code == 404, f"{name}: {response.text}"
        assert response.json()["error"]["code"] == "NOT_FOUND", name
    # Not one of them reached Dotb.
    assert stage2a.fake.requests == []
