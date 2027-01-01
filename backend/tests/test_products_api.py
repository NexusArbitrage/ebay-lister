"""HTTP contract for the review-queue endpoints (PLAN.md §4.4).

Everything here goes through ``TestClient``, so the assertions cover the actual JSON the
review page consumes: field names, the ``details.fields`` shape behind a ``422``, the badge
counts, and the fact that an approval is visible from ``/stats``, ``/review-queue`` and
``/products/{id}/history`` in the same breath.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.paths import get_data_paths
from app.db.enums import OfferStatus, ProductStatus, SkuStatus, VintedListingStatus
from app.models.ebay import EbayCategory, ProductListing
from app.models.product import Product
from app.models.sku import Sku
from app.models.vinted import VintedListing
from app.services import approval_service, image_service, listing_rules
from sqlalchemy import select
from sqlalchemy.orm import Session

from ai_factory import seed_product
from photo_factory import write_photo
from product_factory import (
    DEFAULT_DESCRIPTION,
    DEFAULT_PRICE_CENTS,
    PRODUCTS,
    active_photo_ids,
    detail,
    label_photo_id,
    make_product,
)

QUEUE = "/api/v1/review-queue"
STATS = "/api/v1/stats"


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #
def test_list_filters_searches_and_paginates(client, inbox: Path) -> None:
    first = make_product(client, inbox, title="Alpha Jacket", storage_bin="BIN-1")
    make_product(client, inbox, title="Beta Tee")
    third = make_product(client, inbox, title="Gamma Cap")

    page = client.get(f"{PRODUCTS}?page=1&page_size=2").json()
    assert page["total"] == 3
    assert page["page"] == 1
    assert page["page_size"] == 2
    assert len(page["items"]) == 2

    second_page = client.get(f"{PRODUCTS}?page=2&page_size=2").json()
    assert [row["id"] for row in second_page["items"]] == [third.product_id]

    searched = client.get(f"{PRODUCTS}?q=jacket").json()
    assert [row["id"] for row in searched["items"]] == [first.product_id]
    row = searched["items"][0]
    assert row["title"] == "Alpha Jacket"
    assert row["sku_code"] == first.sku_code
    assert row["active_photo_count"] == 1
    assert row["photo_count"] == 2  # the listing shot plus the excluded label
    assert row["primary_photo_id"] is not None

    binned = client.get(f"{PRODUCTS}?storage_bin=bin-1").json()
    assert [item["id"] for item in binned["items"]] == [first.product_id]


def test_missing_ai_ids_lists_every_draft_without_copy(client, inbox: Path) -> None:
    first = make_product(client, inbox, title="Awaiting AI one", storage_bin="BIN-A1")
    second = make_product(client, inbox, title="Awaiting AI two")
    generated = make_product(client, inbox, title="Already drafted")
    approved = make_product(client, inbox, title="Already approved")
    assert (
        client.post(
            f"{PRODUCTS}/{generated.product_id}/generate", json={"force": False}
        ).status_code
        == 200
    )
    assert client.post(f"{PRODUCTS}/{approved.product_id}/approve").status_code == 200

    body = client.get(f"{PRODUCTS}/missing-ai/ids").json()

    assert body["product_ids"] == [first.product_id, second.product_id]
    assert body["total"] == 2
    assert body["sku_by_id"] == {
        str(first.product_id): first.sku_code,
        str(second.product_id): second.sku_code,
    }
    # The queue badge counts exactly the same backlog.
    assert client.get(QUEUE).json()["counts"]["draft_missing_ai_count"] == 2

    # Search and bin filters are irrelevant to the backlog button: it covers every page.
    filtered = client.get(f"{PRODUCTS}/missing-ai/ids?q=two&storage_bin=BIN-A1&page_size=1")
    assert filtered.json()["product_ids"] == [first.product_id, second.product_id]


def test_has_ai_filter_reflects_generated_copy(client, inbox: Path) -> None:
    generated = make_product(client, inbox, title="Has copy")
    pending = make_product(client, inbox, title="No copy")
    assert (
        client.post(f"{PRODUCTS}/{generated.product_id}/generate", json={"force": False}).json()[
            "succeeded"
        ]
        is True
    )

    with_ai = client.get(f"{PRODUCTS}?has_ai=true").json()
    assert [row["id"] for row in with_ai["items"]] == [generated.product_id]

    without_ai = client.get(f"{PRODUCTS}?has_ai=false").json()
    assert [row["id"] for row in without_ai["items"]] == [pending.product_id]


# --------------------------------------------------------------------------- #
# Storage bins: normalisation, filters, autocomplete and bulk put-away (0 eBay calls)
# --------------------------------------------------------------------------- #
def test_bin_is_normalised_cleared_and_not_too_long(client, inbox: Path) -> None:
    seeded = make_product(client, inbox, title="Bin normalisation")

    saved = client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"storage_bin": "  bin-a3  "})
    assert saved.status_code == 200, saved.text
    assert saved.json()["storage_bin"] == "BIN-A3"

    # Whitespace-only is "no bin", not a bin named spaces.
    cleared = client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"storage_bin": "   "})
    assert cleared.status_code == 200
    assert cleared.json()["storage_bin"] is None

    too_long = client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"storage_bin": "x" * 65})
    assert too_long.status_code == 422
    assert detail(client, seeded.product_id)["storage_bin"] is None


def test_has_bin_filter_and_bin_autocomplete(client, inbox: Path) -> None:
    binned = make_product(client, inbox, title="Shelf one", storage_bin=" bin-10 ")
    other = make_product(client, inbox, title="Shelf two", storage_bin="BIN-2")
    loose = make_product(client, inbox, title="No shelf")
    assert detail(client, binned.product_id)["storage_bin"] == "BIN-10"

    with_bin = client.get(f"{PRODUCTS}?has_bin=true").json()
    assert [row["id"] for row in with_bin["items"]] == [binned.product_id, other.product_id]
    without_bin = client.get(f"{PRODUCTS}?has_bin=false").json()
    assert [row["id"] for row in without_bin["items"]] == [loose.product_id]

    # The exact-bin filter trims and upper-cases both sides.
    matched = client.get(f"{PRODUCTS}?storage_bin=%20bin-2%20").json()
    assert [row["id"] for row in matched["items"]] == [other.product_id]

    bins = client.get(f"{PRODUCTS}/bins")
    assert bins.status_code == 200
    assert bins.json() == ["BIN-2", "BIN-10"]


def test_bulk_bin_assign_moves_clears_and_dedupes(client, inbox: Path) -> None:
    first = make_product(client, inbox, title="Batch one", storage_bin="BIN-OLD")
    second = make_product(client, inbox, title="Batch two")
    third = make_product(client, inbox, title="Batch three")

    response = client.post(
        f"{PRODUCTS}/bins/assign",
        json={
            "product_ids": [first.product_id, second.product_id, first.product_id],
            "storage_bin": " bin-new ",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["storage_bin"] == "BIN-NEW"
    assert body["updated_ids"] == [first.product_id, second.product_id]
    assert body["unchanged_ids"] == []
    assert detail(client, first.product_id)["storage_bin"] == "BIN-NEW"
    assert detail(client, second.product_id)["storage_bin"] == "BIN-NEW"

    repeat = client.post(
        f"{PRODUCTS}/bins/assign",
        json={
            "product_ids": [first.product_id, second.product_id, third.product_id],
            "storage_bin": "BIN-NEW",
        },
    ).json()
    assert repeat["updated_ids"] == [third.product_id]
    assert repeat["unchanged_ids"] == [first.product_id, second.product_id]

    cleared = client.post(
        f"{PRODUCTS}/bins/assign",
        json={"product_ids": [first.product_id, second.product_id], "storage_bin": None},
    ).json()
    assert cleared["storage_bin"] is None
    assert cleared["updated_ids"] == [first.product_id, second.product_id]
    assert detail(client, first.product_id)["storage_bin"] is None


def test_bulk_bin_assign_with_unknown_id_changes_nothing(client, inbox: Path) -> None:
    product = make_product(client, inbox, title="Untouched", storage_bin="BIN-1")

    response = client.post(
        f"{PRODUCTS}/bins/assign",
        json={"product_ids": [product.product_id, 999_999], "storage_bin": "BIN-9"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["details"]["missing_ids"] == [999_999]
    assert detail(client, product.product_id)["storage_bin"] == "BIN-1"


def test_bulk_bin_assign_validates_the_payload(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)

    empty = client.post(f"{PRODUCTS}/bins/assign", json={"product_ids": [], "storage_bin": "BIN-1"})
    assert empty.status_code == 422
    too_many = client.post(
        f"{PRODUCTS}/bins/assign",
        json={"product_ids": list(range(1, 502)), "storage_bin": "BIN-1"},
    )
    assert too_many.status_code == 422
    # An omitted bin key must not silently clear every label.
    omitted = client.post(
        f"{PRODUCTS}/bins/assign", json={"product_ids": [seeded.product_id]}
    )
    assert omitted.status_code == 422
    too_long = client.post(
        f"{PRODUCTS}/bins/assign",
        json={"product_ids": [seeded.product_id], "storage_bin": "x" * 65},
    )
    assert too_long.status_code == 422
    assert detail(client, seeded.product_id)["storage_bin"] is None


def test_batch_postage_preset_assigns_clears_and_reports_skips(client, inbox: Path) -> None:
    draft = make_product(client, inbox, title="Batch postage one")
    pinned = make_product(
        client,
        inbox,
        title="Batch postage pinned",
        patch={"fulfillment_policy_id": "6000000001"},
    )

    response = client.post(
        f"{PRODUCTS}/postage-preset/assign",
        json={
            "product_ids": [draft.product_id, pinned.product_id, 999_999],
            "postage_preset": " Small_Parcel ",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "POSTAGE_PRESET_ASSIGN"
    assert (body["total"], body["succeeded"], body["skipped"], body["failed"]) == (3, 1, 1, 1)
    rows = {row["product_id"]: row for row in body["results"]}
    assert rows[draft.product_id]["outcome"] == "SUCCEEDED"
    assert rows[pinned.product_id]["code"] == "POLICY_PINNED"
    assert rows[999_999]["code"] == "NOT_FOUND"
    assert detail(client, draft.product_id)["postage_preset"] == "small_parcel"
    assert detail(client, pinned.product_id)["postage_preset"] is None

    cleared = client.post(
        f"{PRODUCTS}/postage-preset/assign",
        json={"product_ids": [draft.product_id], "postage_preset": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["succeeded"] == 1
    assert detail(client, draft.product_id)["postage_preset"] is None


def test_batch_approve_reports_field_errors_and_skips_non_drafts(client, inbox: Path) -> None:
    good = make_product(client, inbox, title="Batch good")
    broken = make_product(client, inbox, title="Batch broken", price_cents=None)

    response = client.post(
        f"{PRODUCTS}/approve-batch",
        json={"product_ids": [good.product_id, broken.product_id]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "APPROVE"
    assert (body["succeeded"], body["failed"], body["skipped"]) == (1, 1, 0)
    rows = {row["product_id"]: row for row in body["results"]}
    assert rows[good.product_id]["outcome"] == "SUCCEEDED"
    assert rows[broken.product_id]["outcome"] == "FAILED"
    assert rows[broken.product_id]["code"] == approval_service.APPROVAL_ERROR_CODE
    assert rows[broken.product_id]["fields"] == {"price_cents": approval_service.MSG_PRICE_MISSING}
    assert detail(client, good.product_id)["status"] == "APPROVED"
    assert detail(client, broken.product_id)["status"] == "DRAFT"

    repeat = client.post(
        f"{PRODUCTS}/approve-batch", json={"product_ids": [good.product_id]}
    ).json()
    assert repeat["skipped"] == 1
    assert repeat["results"][0]["code"] == "NOT_DRAFT"


def test_batch_routes_validate_their_payloads(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    for path, payload in (
        (f"{PRODUCTS}/postage-preset/assign", {"product_ids": [], "postage_preset": "tracked"}),
        (
            f"{PRODUCTS}/postage-preset/assign",
            {"product_ids": list(range(1, 502)), "postage_preset": "tracked"},
        ),
        # The preset key is required; omitting it must not clear every item's class.
        (f"{PRODUCTS}/postage-preset/assign", {"product_ids": [seeded.product_id]}),
        (f"{PRODUCTS}/approve-batch", {"product_ids": []}),
        (f"{PRODUCTS}/approve-batch", {"product_ids": list(range(1, 502))}),
    ):
        assert client.post(path, json=payload).status_code == 422, payload

    unknown = client.post(
        f"{PRODUCTS}/postage-preset/assign",
        json={"product_ids": [seeded.product_id], "postage_preset": "drone_drop"},
    )
    assert unknown.status_code == 422
    assert unknown.json()["error"]["code"] == "POSTAGE_PRESET_UNKNOWN"
    assert detail(client, seeded.product_id)["postage_preset"] is None


def test_invalid_sort_and_status_are_rejected(client) -> None:
    bad_sort = client.get(f"{PRODUCTS}?sort=sideways")
    assert bad_sort.status_code == 422
    assert bad_sort.json()["error"]["code"] == "INVALID_SORT"

    assert client.get(f"{PRODUCTS}?status=NOPE").status_code == 422


def test_detail_returns_ordered_photos_and_the_latest_generation(client, inbox: Path) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    assert (
        client.post(f"{PRODUCTS}/{seeded.product_id}/generate", json={"force": False}).status_code
        == 200
    )

    body = detail(client, seeded.product_id)

    assert body["active_photo_count"] == 2
    assert [photo["is_primary"] for photo in body["photos"]] == [True, False]
    assert body["photos"][0]["sort_index"] < body["photos"][1]["sort_index"]
    primary = body["photos"][0]
    # The media URL carries the photo's content version (``{revision}-{sha256[:12]}``): photo
    # ids are recycled once a draft is deleted, so the id alone cannot key the browser cache.
    assert primary["thumbnail_url"].startswith(
        f"/api/v1/media/photos/{primary['id']}?size=thumb&v={primary['revision']}-"
    )
    assert [photo["is_qr_boundary"] for photo in body["excluded_photos"]] == [True]
    assert body["latest_generation"]["status"] == "SUCCESS"
    assert body["latest_generation"]["triggered_by"] == "MANUAL"


def test_review_queue_orders_fifo_and_reports_counts(client, inbox: Path) -> None:
    oldest = make_product(client, inbox, title="First in")
    middle = make_product(client, inbox, title="Second in")
    newest = make_product(client, inbox, title="Third in")

    assert client.post(f"{PRODUCTS}/{middle.product_id}/approve").status_code == 200

    body = client.get(QUEUE).json()

    assert [row["id"] for row in body["items"]] == [oldest.product_id, newest.product_id]
    assert body["total"] == 2
    assert body["counts"] == {
        "draft_count": 2,
        "draft_missing_ai_count": 2,
        "approved_count": 1,
    }


# --------------------------------------------------------------------------- #
# Edits
# --------------------------------------------------------------------------- #
def _set_status(db: Session, product_id: int, status: ProductStatus) -> None:
    """Move a product's status directly: publishing needs eBay, this test does not."""
    product = db.get(Product, product_id)
    assert product is not None
    product.status = status
    db.commit()


def test_notes_are_editable_until_published_then_locked(
    client, inbox: Path, db_session: Session
) -> None:
    draft = make_product(client, inbox, title="Draft tee", notes="small repair at the left cuff")
    bare = make_product(client, inbox, title="No notes tee")
    published = make_product(client, inbox, title="Published tee", notes="original notes")
    failed = make_product(client, inbox, title="Failed publish tee")
    _set_status(db_session, published.product_id, ProductStatus.PUBLISHED)
    _set_status(db_session, failed.product_id, ProductStatus.PUBLISH_FAILED)

    # ``has_notes`` lets a queue row show its pill without fetching every detail.
    rows = {row["id"]: row for row in client.get(PRODUCTS).json()["items"]}
    assert rows[draft.product_id]["has_notes"] is True
    assert rows[published.product_id]["has_notes"] is True
    assert rows[bare.product_id]["has_notes"] is False

    # A notes-only PATCH leaves the rest of the draft alone.
    edited = client.patch(f"{PRODUCTS}/{draft.product_id}", json={"notes": "100% cotton"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["notes"] == "100% cotton"
    assert edited.json()["title"] == "Draft tee"
    assert edited.json()["price_cents"] == DEFAULT_PRICE_CENTS

    # APPROVED and PUBLISH_FAILED are still editable.
    assert client.post(f"{PRODUCTS}/{draft.product_id}/approve").status_code == 200
    approved = client.patch(f"{PRODUCTS}/{draft.product_id}", json={"notes": "freshly cleaned"})
    assert approved.status_code == 200, approved.text
    assert approved.json()["notes"] == "freshly cleaned"
    retried = client.patch(f"{PRODUCTS}/{failed.product_id}", json={"notes": "retry notes"})
    assert retried.status_code == 200, retried.text

    # The editor sends every field, so an unchanged notes value may ride along with another
    # edit to a live listing...
    same_notes = client.patch(
        f"{PRODUCTS}/{published.product_id}",
        json={"notes": "original notes", "storage_bin": "BIN-P1"},
    )
    assert same_notes.status_code == 200, same_notes.text
    assert same_notes.json()["storage_bin"] == "BIN-P1"

    # ...but a real change after publishing is a 409 and writes nothing.
    locked = client.patch(f"{PRODUCTS}/{published.product_id}", json={"notes": "new facts"})
    assert locked.status_code == 409
    error = locked.json()["error"]
    assert error["code"] == "PRODUCT_NOTES_LOCKED"
    assert error["details"]["status"] == "PUBLISHED"
    assert detail(client, published.product_id)["notes"] == "original notes"


def test_quantity_is_editable_until_published_then_locked(
    client, inbox: Path, db_session: Session
) -> None:
    draft = make_product(client, inbox, title="Three-of-a-kind tee")
    published = make_product(client, inbox, title="Live jacket")
    failed = make_product(client, inbox, title="Failed publish coat")
    _set_status(db_session, published.product_id, ProductStatus.PUBLISHED)
    _set_status(db_session, failed.product_id, ProductStatus.PUBLISH_FAILED)

    # A new draft advertises one, and the editor's PATCH persists a change to it.
    assert detail(client, draft.product_id)["quantity"] == 1
    edited = client.patch(f"{PRODUCTS}/{draft.product_id}", json={"quantity": 4})
    assert edited.status_code == 200, edited.text
    assert edited.json()["quantity"] == 4
    assert edited.json()["title"] == "Three-of-a-kind tee"

    # APPROVED and PUBLISH_FAILED are still editable (a failed publish can be fixed).
    assert client.post(f"{PRODUCTS}/{draft.product_id}/approve").status_code == 200
    approved = client.patch(f"{PRODUCTS}/{draft.product_id}", json={"quantity": 2})
    assert approved.status_code == 200, approved.text
    assert approved.json()["quantity"] == 2
    assert client.patch(f"{PRODUCTS}/{failed.product_id}", json={"quantity": 3}).status_code == 200

    # 0 is a sold-out/sync outcome written by Inventory, never something the editor sends.
    zero = client.patch(f"{PRODUCTS}/{draft.product_id}", json={"quantity": 0})
    assert zero.status_code == 422

    # The editor sends the whole form, so an unchanged quantity may ride along with another
    # edit to a live listing...
    same = client.patch(
        f"{PRODUCTS}/{published.product_id}",
        json={"quantity": 1, "storage_bin": "BIN-Q1"},
    )
    assert same.status_code == 200, same.text
    assert same.json()["storage_bin"] == "BIN-Q1"

    # ...but a real change after publishing is a 409 and writes nothing.
    locked = client.patch(f"{PRODUCTS}/{published.product_id}", json={"quantity": 5})
    assert locked.status_code == 409
    error = locked.json()["error"]
    assert error["code"] == "PRODUCT_QUANTITY_LOCKED"
    assert error["details"]["status"] == "PUBLISHED"
    assert error["details"]["quantity"] == 1
    assert detail(client, published.product_id)["quantity"] == 1


def test_patch_persists_edits_across_a_reload(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    before = detail(client, seeded.product_id)

    response = client.patch(
        f"{PRODUCTS}/{seeded.product_id}",
        json={
            "title": "  Corrected title  ",
            "price_cents": 1_999,
            "condition_code": "USED_ACCEPTABLE",
            "category_id": "57988",
            "category_name": "Men's Coats & Jackets",
            "storage_bin": "BIN-Z9",
            "notes": "sleeve repaired",
            "item_specifics": {"Size": "M", "Colour": "Black"},
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["title"] == "Corrected title"
    assert body["price_cents"] == 1_999
    assert body["storage_bin"] == "BIN-Z9"
    assert body["updated_at"] >= before["updated_at"]

    reloaded = detail(client, seeded.product_id)
    assert reloaded["title"] == "Corrected title"
    assert reloaded["price_cents"] == 1_999
    assert reloaded["condition_code"] == "USED_ACCEPTABLE"
    assert reloaded["category_name"] == "Men's Coats & Jackets"
    assert reloaded["notes"] == "sleeve repaired"
    assert reloaded["item_specifics"] == {"Size": "M", "Colour": "Black"}
    assert reloaded["status"] == "DRAFT"
def test_manual_copy_guardrails_return_field_mapped_errors(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    cases = [
        ({"title": "Replica Band Tee"}, "title", "Replica"),
        (
            {
                "title": (
                    "TomTom Via 52 sat nav GPS device with mount and in-car charger black screen"
                )
            },
            "title",
            "mount",
        ),
        (
            {
                "title": (
                    "Amazon Fire TV Stick streaming media player with remote control and "
                    "cable black"
                )
            },
            "title",
            "cable",
        ),
        ({"description": "Good condition throughout."}, "description", "Good condition"),
        ({"description": "Comes with the original box."}, "description", "box"),
        (
            {"description": "Black tee.\n\nCondition: Excellent\n\nClean throughout."},
            "description",
            "Condition",
        ),
    ]

    for payload, field, term in cases:
        response = client.patch(f"{PRODUCTS}/{seeded.product_id}", json=payload)

        assert response.status_code == 422, response.text
        error = response.json()["error"]
        assert error["code"] == "LISTING_COPY_INVALID"
        assert term in error["details"]["fields"][field]

    # Nothing from a rejected edit reached the row.
    body = detail(client, seeded.product_id)
    assert body["title"] == "Vintage 1994 Band Graphic T-Shirt"
    assert "Black cotton band tee" in body["description"]


def test_manual_server_ram_contradictions_are_field_mapped(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)

    response = client.patch(
        f"{PRODUCTS}/{seeded.product_id}",
        json={
            "title": "Hynix 16GB DDR4 Laptop Memory SO-DIMM",
            "description": "Hynix PC4-3200AA-R ECC Registered RDIMM server memory.",
            "item_specifics": {"Form Factor": "SO-DIMM", "Type": "DDR4 SDRAM"},
        },
    )

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "LISTING_COPY_INVALID"
    fields = error["details"]["fields"]
    assert fields["title"] == listing_rules.MSG_SERVER_RAM_CONTRADICTION
    assert fields["item_specifics"] == listing_rules.MSG_SERVER_RAM_CONTRADICTION
    stored = detail(client, seeded.product_id)
    assert stored["title"] == "Vintage 1994 Band Graphic T-Shirt"


def test_accessory_title_is_allowed_in_an_accessory_category(client, inbox: Path) -> None:
    seeded = make_product(
        client,
        inbox,
        title="Phone Charger",
        description="Mains charger with a coiled cable.",
        patch={"category_name": "Chargers & Cradles"},
    )
    assert detail(client, seeded.product_id)["title"] == "Phone Charger"


def test_non_copy_edits_do_not_demand_a_description(client, inbox: Path) -> None:
    """A draft with no copy yet still takes its metadata.

    ``PATCH {notes}`` is the review editor's on-blur "Notes for AI" save and the flush behind
    *Generate AI* — the button that exists to write the missing description. ``PATCH
    {storage_bin}`` is the inventory page's put-away. Neither one writes prose, so neither one
    may be refused by the "a description is required" rule. The combined patch is the shape
    *Save draft* now sends: the editor posts only the fields the operator changed
    (``dirtyPayloadFromForm``), so binning a blank draft arrives as ``{storage_bin, quantity,
    notes}`` instead of the whole form with ``description: null``.
    """
    blank = seed_product(client, inbox)  # ingested and nothing typed yet: no title, no description

    notes = client.patch(
        f"{PRODUCTS}/{blank.product_id}", json={"notes": "sleeve print is cracked"}
    )
    assert notes.status_code == 200, notes.text
    assert notes.json()["notes"] == "sleeve print is cracked"

    binned = client.patch(f"{PRODUCTS}/{blank.product_id}", json={"storage_bin": "BIN-A1"})
    assert binned.status_code == 200, binned.text
    assert binned.json()["storage_bin"] == "BIN-A1"

    saved = client.patch(
        f"{PRODUCTS}/{blank.product_id}",
        json={"storage_bin": "BIN-A1", "quantity": 3, "notes": "sleeve print is cracked"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["quantity"] == 3

    body = detail(client, blank.product_id)
    assert body["notes"] == "sleeve print is cracked"
    assert body["storage_bin"] == "BIN-A1"
    assert body["quantity"] == 3
    assert body["description"] is None  # the copy is still the AI pass's job
    assert body["status"] == "DRAFT"


def test_a_blank_description_is_still_refused_when_the_save_touches_it(
    client, inbox: Path
) -> None:
    """Naming ``description`` in the patch is still a field-mapped 422.

    The API contract is unchanged: the missing-description rule keys on the patch *writing*
    ``description``. What changed is the editor — *Save draft* no longer sends the whole form,
    so it only reaches this 422 when the operator really did clear the description.
    """
    blank = seed_product(client, inbox)

    response = client.patch(
        f"{PRODUCTS}/{blank.product_id}",
        json={"title": "Typed title", "description": None, "notes": "typo fixed"},
    )

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "LISTING_COPY_INVALID"
    assert error["details"]["fields"] == {
        "description": listing_rules.MSG_DESCRIPTION_MISSING
    }
    # Nothing from the refused save reached the row, notes included.
    stored = detail(client, blank.product_id)
    assert stored["title"] is None
    assert stored["notes"] is None


def test_clearing_the_description_of_a_draft_with_copy_is_refused(client, inbox: Path) -> None:
    """The 422 *Save draft* can still hit: the operator empties the description they had.

    Everything else in the same patch is rolled back with it — a refused save must not leave
    half of itself behind on the row.
    """
    seeded = make_product(client, inbox)

    response = client.patch(
        f"{PRODUCTS}/{seeded.product_id}",
        json={"description": None, "notes": "typo fixed", "storage_bin": "BIN-B2"},
    )

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "LISTING_COPY_INVALID"
    assert error["details"]["fields"] == {
        "description": listing_rules.MSG_DESCRIPTION_MISSING
    }
    stored = detail(client, seeded.product_id)
    assert stored["description"] == DEFAULT_DESCRIPTION
    assert stored["notes"] is None
    assert stored["storage_bin"] is None


def test_a_metadata_only_patch_still_validates_the_stored_copy(
    client, inbox: Path, db_session: Session
) -> None:
    """Relaxing the missing-description rule must not relax the rest of the guardrails.

    Clearing the note that justified a Condition/Flaw section is refused even though the patch
    never mentions the description: the stored copy would become unpublishable.
    """
    seeded = make_product(client, inbox, notes="light stain on the front hem")
    product = db_session.get(Product, seeded.product_id)
    assert product is not None
    product.description = "Black tee.\n\nCondition: Excellent\n\nClean throughout."
    db_session.commit()

    response = client.patch(
        f"{PRODUCTS}/{seeded.product_id}", json={"notes": "washed once and stored flat"}
    )

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "LISTING_COPY_INVALID"
    assert listing_rules.MSG_SECTION in error["details"]["fields"]["description"]
    assert detail(client, seeded.product_id)["notes"] == "light stain on the front hem"



def test_manual_product_code_changes_keep_the_bare_footer_in_sync(client, inbox: Path) -> None:
    seeded = make_product(client, inbox, product_code=None)

    first = client.patch(
        f"{PRODUCTS}/{seeded.product_id}",
        json={"description": "Black cotton tee.\n\nMPN: OTHER-123"},
    )
    assert first.status_code == 200, first.text

    added = client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"product_code": "111"})
    assert added.status_code == 200, added.text
    assert added.json()["description"] == "Black cotton tee.\n\nMPN: OTHER-123\n\n111"

    changed = client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"product_code": "222"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["description"] == "Black cotton tee.\n\nMPN: OTHER-123\n\n222"

    cleared = client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"product_code": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["description"] == "Black cotton tee.\n\nMPN: OTHER-123"





def test_a_postage_preset_is_set_cleared_and_inherited(client, inbox: Path) -> None:
    """The per-item postage override is a plain nullable field pair on the product row."""
    seeded = make_product(client, inbox)
    assert detail(client, seeded.product_id)["postage_preset"] is None
    assert detail(client, seeded.product_id)["fulfillment_policy_id"] is None

    # Names travel through a ``<select>``, so they are trimmed and lower-cased on the way in.
    patched = client.patch(
        f"{PRODUCTS}/{seeded.product_id}", json={"postage_preset": "  Medium_Parcel "}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["postage_preset"] == "medium_parcel"
    assert patched.json()["fulfillment_policy_id"] is None

    pinned = client.patch(
        f"{PRODUCTS}/{seeded.product_id}", json={"fulfillment_policy_id": " 6000000002 "}
    )
    assert pinned.json()["fulfillment_policy_id"] == "6000000002"
    assert pinned.json()["postage_preset"] == "medium_parcel"

    # ``null`` clears, which is the documented way back to the account default.
    cleared = client.patch(
        f"{PRODUCTS}/{seeded.product_id}",
        json={"postage_preset": None, "fulfillment_policy_id": None},
    )
    assert cleared.json()["postage_preset"] is None
    assert cleared.json()["fulfillment_policy_id"] is None

def test_costs_are_set_cleared_and_never_required(client, inbox: Path) -> None:
    """P5: a COGS is optional local money — stored as typed, cleared with ``null``."""
    seeded = make_product(client, inbox)
    assert detail(client, seeded.product_id)["cost_cents"] is None
    assert detail(client, seeded.product_id)["postage_cost_cents"] is None

    patched = client.patch(
        f"{PRODUCTS}/{seeded.product_id}",
        json={"cost_cents": 400, "postage_cost_cents": 700},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["cost_cents"] == 400
    assert patched.json()["postage_cost_cents"] == 700
    # Read back from a fresh request, so the value really is on the row.
    reloaded = detail(client, seeded.product_id)
    assert (reloaded["cost_cents"], reloaded["postage_cost_cents"]) == (400, 700)

    # A free item is a legitimate COGS of 0 — distinct from "not known yet".
    zero = client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"cost_cents": 0})
    assert zero.json()["cost_cents"] == 0

    cleared = client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"cost_cents": None})
    assert cleared.json()["cost_cents"] is None
    assert cleared.json()["postage_cost_cents"] == 700




def test_patch_rejects_unknown_fields_and_over_long_titles(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)

    unknown = client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"nonsense": 1})
    assert unknown.status_code == 422
    assert unknown.json()["error"]["code"] == "VALIDATION_ERROR"

    too_long = client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"title": "x" * 81})
    assert too_long.status_code == 422
    assert too_long.json()["error"]["details"]["fields"][0]["loc"] == "body.title"
    assert detail(client, seeded.product_id)["title"] != "x" * 81


# --------------------------------------------------------------------------- #
# Photo curation
# --------------------------------------------------------------------------- #
def test_photo_order_round_trip_sets_the_primary(client, inbox: Path) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    ids = active_photo_ids(client, seeded.product_id)

    response = client.put(
        f"{PRODUCTS}/{seeded.product_id}/photos/order",
        json={"photo_ids": list(reversed(ids))},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["product_id"] == seeded.product_id
    assert [photo["id"] for photo in body["photos"]] == list(reversed(ids))
    assert [photo["sort_index"] for photo in body["photos"]] == [0, 1]
    assert [photo["is_primary"] for photo in body["photos"]] == [True, False]
    assert body["photos"][0]["id"] == list(reversed(ids))[0]
    assert len(body["excluded_photos"]) == 1

    rejected = client.put(
        f"{PRODUCTS}/{seeded.product_id}/photos/order", json={"photo_ids": ids[:1]}
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "INVALID_PHOTO_ORDER"


def test_exclude_promotes_a_primary_and_restore_appends(client, inbox: Path) -> None:
    seeded = make_product(client, inbox, extra_photos=2)
    ids = active_photo_ids(client, seeded.product_id)
    primary, successor = ids[0], ids[1]

    excluded = client.post(f"{PRODUCTS}/{seeded.product_id}/photos/{primary}/exclude")

    assert excluded.status_code == 200, excluded.text
    body = excluded.json()
    assert body["photo"]["id"] == primary
    assert body["photo"]["status"] == "EXCLUDED"
    assert body["promoted_photo_id"] == successor
    assert [photo["id"] for photo in body["photos"]] == [successor]
    assert body["photos"][0]["is_primary"] is True

    again = client.post(f"{PRODUCTS}/{seeded.product_id}/photos/{primary}/exclude")
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "PHOTO_ALREADY_EXCLUDED"

    restored = client.post(f"{PRODUCTS}/{seeded.product_id}/photos/{primary}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["photo"]["status"] == "INGESTED"
    assert restored.json()["promoted_photo_id"] is None
    assert {photo["id"] for photo in restored.json()["photos"]} == set(ids)


def test_the_label_photo_cannot_be_restored(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    label = label_photo_id(client, seeded.product_id)

    response = client.post(f"{PRODUCTS}/{seeded.product_id}/photos/{label}/restore")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "CANNOT_RESTORE_LABEL_PHOTO"


# --------------------------------------------------------------------------- #
# Approval
# --------------------------------------------------------------------------- #
def test_approve_reports_field_errors_then_succeeds(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    assert (
        client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"price_cents": None}).status_code
        == 200
    )

    rejected = client.post(f"{PRODUCTS}/{seeded.product_id}/approve")

    assert rejected.status_code == 422
    error = rejected.json()["error"]
    assert error["code"] == approval_service.APPROVAL_ERROR_CODE
    assert error["details"]["fields"] == {"price_cents": approval_service.MSG_PRICE_MISSING}
    assert detail(client, seeded.product_id)["status"] == "DRAFT"
    assert client.get(f"{PRODUCTS}/{seeded.product_id}/history").json() == []

    assert (
        client.patch(
            f"{PRODUCTS}/{seeded.product_id}", json={"price_cents": DEFAULT_PRICE_CENTS}
        ).status_code
        == 200
    )

    approved = client.post(f"{PRODUCTS}/{seeded.product_id}/approve")

    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["product"]["status"] == "APPROVED"
    assert body["product"]["storage_bin"] is None
    assert body["product"]["product_code"] is None
    assert body["history"]["from_status"] == "DRAFT"
    assert body["history"]["to_status"] == "APPROVED"
    assert body["history"]["actor"] == "USER"

    history = client.get(f"{PRODUCTS}/{seeded.product_id}/history").json()
    assert len(history) == 1
    assert history[0]["to_status"] == "APPROVED"

    stats = client.get(STATS).json()
    assert stats["products_by_status"]["DRAFT"] == 0
    assert stats["products_by_status"]["APPROVED"] == 1
    assert stats["pending_review"] == 0
    assert stats["approved_not_published"] == 1

    assert client.get(QUEUE).json()["total"] == 0
    assert client.post(f"{PRODUCTS}/{seeded.product_id}/approve").status_code == 409


def test_all_missing_fields_are_reported_together(client, inbox: Path) -> None:
    seeded = make_product(client, inbox, price_cents=None, condition_code=None, category_id=None)
    assert client.patch(f"{PRODUCTS}/{seeded.product_id}", json={"title": ""}).status_code == 200

    rejected = client.post(f"{PRODUCTS}/{seeded.product_id}/approve")

    assert rejected.status_code == 422
    assert set(rejected.json()["error"]["details"]["fields"]) == {
        "title",
        "price_cents",
        "condition_code",
        "category_id",
    }
    assert detail(client, seeded.product_id)["status"] == "DRAFT"


def test_a_saved_bin_does_not_make_a_blank_draft_approvable(client, inbox: Path) -> None:
    """*Save draft* accepting a blank draft must not loosen approval.

    The operator bins a freshly ingested item and presses Approve straight away: the bin save
    succeeds (no description needed for metadata) and approval then names everything that is
    genuinely missing — including the description the AI pass has not written yet.
    """
    blank = seed_product(client, inbox)
    saved = client.patch(f"{PRODUCTS}/{blank.product_id}", json={"storage_bin": "BIN-A1"})
    assert saved.status_code == 200, saved.text

    rejected = client.post(f"{PRODUCTS}/{blank.product_id}/approve")

    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == approval_service.APPROVAL_ERROR_CODE
    assert error["details"]["fields"] == {
        "title": approval_service.MSG_TITLE_MISSING,
        "price_cents": approval_service.MSG_PRICE_MISSING,
        "condition_code": approval_service.MSG_CONDITION_MISSING,
        "category_id": approval_service.MSG_CATEGORY_MISSING,
        "description": listing_rules.MSG_DESCRIPTION_MISSING,
    }
    stored = detail(client, blank.product_id)
    assert stored["status"] == "DRAFT"
    assert stored["storage_bin"] == "BIN-A1"
    assert client.get(f"{PRODUCTS}/{blank.product_id}/history").json() == []

    # With the only listing photo excluded, approval names that too.
    for photo_id in active_photo_ids(client, blank.product_id):
        excluded = client.post(
            f"{PRODUCTS}/{blank.product_id}/photos/{photo_id}/exclude"
        )
        assert excluded.status_code == 200, excluded.text

    photoless = client.post(f"{PRODUCTS}/{blank.product_id}/approve")

    assert photoless.status_code == 422
    assert photoless.json()["error"]["details"]["fields"]["photos"] == (
        approval_service.MSG_PHOTOS_MISSING
    )


def test_approval_needs_at_least_one_photo(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    for photo_id in active_photo_ids(client, seeded.product_id):
        assert (
            client.post(f"{PRODUCTS}/{seeded.product_id}/photos/{photo_id}/exclude").status_code
            == 200
        )

    rejected = client.post(f"{PRODUCTS}/{seeded.product_id}/approve")

    assert rejected.status_code == 422
    assert rejected.json()["error"]["details"]["fields"] == {
        "photos": approval_service.MSG_PHOTOS_MISSING
    }


# --------------------------------------------------------------------------- #
# Transitions, stats and 404s
# --------------------------------------------------------------------------- #
def test_unapprove_and_archive_round_trip(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)
    assert client.post(f"{PRODUCTS}/{seeded.product_id}/approve").status_code == 200

    unapproved = client.post(f"{PRODUCTS}/{seeded.product_id}/unapprove")

    assert unapproved.status_code == 200, unapproved.text
    assert unapproved.json()["product"]["status"] == "DRAFT"
    assert unapproved.json()["history"]["from_status"] == "APPROVED"
    assert client.post(f"{PRODUCTS}/{seeded.product_id}/unapprove").status_code == 409

    archived = client.post(f"{PRODUCTS}/{seeded.product_id}/archive")

    assert archived.status_code == 200, archived.text
    body = archived.json()
    assert body["product"]["status"] == "ARCHIVED"
    assert body["product"]["archived_at"] is not None
    assert client.post(f"{PRODUCTS}/{seeded.product_id}/archive").status_code == 409

    history = client.get(f"{PRODUCTS}/{seeded.product_id}/history").json()
    assert [(row["from_status"], row["to_status"]) for row in history] == [
        ("DRAFT", "APPROVED"),
        ("APPROVED", "DRAFT"),
        ("DRAFT", "ARCHIVED"),
    ]

    listed = client.get(PRODUCTS).json()
    assert listed["total"] == 0
    archived_only = client.get(f"{PRODUCTS}?status=ARCHIVED").json()
    assert [row["id"] for row in archived_only["items"]] == [seeded.product_id]


def test_stats_count_orphan_photos(client, inbox: Path) -> None:
    make_product(client, inbox)
    fresh = client.get(STATS).json()
    assert fresh["orphan_photos"] == 0

    # A shot with no label before it is exactly what the inbox tray calls an orphan.
    write_photo(inbox / "IMG_9001.jpg", captured_at="2026:08:12 11:00:00", tint=-200)
    scan = client.post("/api/v1/ingest/scan", json=None)
    assert scan.status_code == 200, scan.text
    assert scan.json()["counts"]["photos_orphaned"] == 1

    after = client.get(STATS).json()
    assert after["orphan_photos"] == 1
    assert after["total_photos"] == fresh["total_photos"] + 1


def test_unknown_products_and_photos_are_404s(client, inbox: Path) -> None:
    missing = 999_999
    assert client.get(f"{PRODUCTS}/{missing}").status_code == 404
    assert client.patch(f"{PRODUCTS}/{missing}", json={"title": "nope"}).status_code == 404
    assert client.post(f"{PRODUCTS}/{missing}/approve").status_code == 404
    assert client.post(f"{PRODUCTS}/{missing}/unapprove").status_code == 404
    assert client.post(f"{PRODUCTS}/{missing}/archive").status_code == 404
    assert client.get(f"{PRODUCTS}/{missing}/history").status_code == 404
    assert (
        client.put(f"{PRODUCTS}/{missing}/photos/order", json={"photo_ids": []}).status_code == 404
    )

    seeded = make_product(client, inbox)
    assert (
        client.post(f"{PRODUCTS}/{seeded.product_id}/photos/{missing}/exclude").status_code == 404
    )


def test_openapi_lists_the_step_5_routes(client) -> None:
    paths = client.get("/openapi.json").json()["paths"]

    for suffix in (
        "/products",
        "/products/{product_id}",
        "/products/missing-ai/ids",
        "/products/postage-preset/assign",
        "/products/approve-batch",
        "/products/{product_id}/category",
        "/products/{product_id}/photos/order",
        "/products/{product_id}/photos/{photo_id}/exclude",
        "/products/{product_id}/photos/{photo_id}/restore",
        "/products/{product_id}/approve",
        "/products/{product_id}/unapprove",
        "/products/{product_id}/archive",
        "/products/{product_id}/history",
        "/review-queue",
    ):
        assert f"/api/v1{suffix}" in paths, suffix

    # One product id carries read, edit and the two removals (soft archive, hard draft delete).
    assert "delete" in paths["/api/v1/products/{product_id}"]


# --------------------------------------------------------------------------- #
# Session B: chip swap (POST /products/{id}/category)
# --------------------------------------------------------------------------- #
CATEGORY_ROUTE = "/api/v1/products/{product_id}/category"


def seed_cached_categories(db: Session) -> None:
    """Parent 11450 plus leaves 15687 / 15690 in the default tree."""
    db.add_all(
        [
            EbayCategory(
                category_tree_id="0",
                category_id="11450",
                name="Clothing & Accessories",
                full_path="Clothing & Accessories",
                is_leaf=False,
                marketplace_id="EBAY_US",
            ),
            EbayCategory(
                category_tree_id="0",
                category_id="15687",
                name="Men's T-Shirts",
                full_path="Clothing & Accessories > Men's T-Shirts",
                parent_category_id="11450",
                is_leaf=True,
                marketplace_id="EBAY_US",
            ),
            EbayCategory(
                category_tree_id="0",
                category_id="15690",
                name="Men's Jeans",
                full_path="Clothing & Accessories > Men's Jeans",
                parent_category_id="11450",
                is_leaf=True,
                marketplace_id="EBAY_US",
            ),
        ]
    )
    db.commit()


def test_category_swap_marks_manual_and_fills_from_the_cache(
    client, inbox: Path, db_session: Session
) -> None:
    seed_cached_categories(db_session)
    seeded = make_product(client, inbox, category_id="15687")

    response = client.post(
        CATEGORY_ROUTE.format(product_id=seeded.product_id), json={"category_id": "15690"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["product"]["category_id"] == "15690"
    assert body["product"]["category_name"] == "Men's Jeans"
    assert body["product"]["category_path"] == "Clothing & Accessories > Men's Jeans"
    assert body["product"]["category_source"] == "manual"
    assert body["warnings"] == []
    assert detail(client, seeded.product_id)["category_source"] == "manual"


def test_category_swap_rejects_a_parent_category(
    client, inbox: Path, db_session: Session
) -> None:
    seed_cached_categories(db_session)
    seeded = make_product(client, inbox)

    response = client.post(
        CATEGORY_ROUTE.format(product_id=seeded.product_id), json={"category_id": "11450"}
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "CATEGORY_NOT_LEAF"
    assert detail(client, seeded.product_id)["category_id"] == "15687"


def test_category_swap_is_locked_after_publish(
    client, inbox: Path, db_session: Session
) -> None:
    seeded = make_product(client, inbox)
    _set_status(db_session, seeded.product_id, ProductStatus.PUBLISHED)

    response = client.post(
        CATEGORY_ROUTE.format(product_id=seeded.product_id), json={"category_id": "15690"}
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "PRODUCT_CATEGORY_LOCKED"
    assert detail(client, seeded.product_id)["category_id"] == "15687"


def test_category_swap_validates_payload_and_product(client, inbox: Path) -> None:
    seeded = make_product(client, inbox)

    empty = client.post(CATEGORY_ROUTE.format(product_id=seeded.product_id), json={})
    assert empty.status_code == 422
    blank = client.post(
        CATEGORY_ROUTE.format(product_id=seeded.product_id), json={"category_id": "  "}
    )
    assert blank.status_code == 422
    missing = client.post(
        CATEGORY_ROUTE.format(product_id=999_999), json={"category_id": "15690"}
    )
    assert missing.status_code == 404


# --------------------------------------------------------------------------- #
# Session C: draft removal (DELETE /products/{id})
# --------------------------------------------------------------------------- #
def _draft_files(client, product_id: int) -> list[Path]:
    """The local files a draft owns: archive copy, thumbnail and vision copy per photo."""
    paths = get_data_paths()
    payload = detail(client, product_id)
    files: list[Path] = []
    for photo in [*payload["photos"], *payload["excluded_photos"]]:
        files.append(image_service.processed_file(paths, photo["stored_path"]))
        files.append(image_service.thumbnail_file(paths, photo["id"]))
        files.append(image_service.ai_file(paths, photo["id"]))
    return files


def _sku_state(db: Session, code: str) -> Sku:
    """The stored SKU row, re-read from the database after an API call committed."""
    db.expire_all()
    sku = db.scalar(select(Sku).where(Sku.code == code))
    assert sku is not None
    return sku


def test_deleting_a_draft_removes_its_rows_files_and_frees_the_sku(
    client, inbox: Path, db_session: Session
) -> None:
    """The whole point of the action: the draft goes, its label and its files go with it."""
    seeded = make_product(client, inbox)
    present = [path for path in _draft_files(client, seeded.product_id) if path.exists()]
    assert len(present) >= 4, "ingestion should have written both photos and their thumbnails"

    response = client.delete(f"{PRODUCTS}/{seeded.product_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["product_id"] == seeded.product_id
    assert body["sku_code"] == seeded.sku_code
    assert body["sku_freed"] is True
    assert body["deleted_photos"] == 2  # the listing shot plus the excluded QR label
    assert body["photos_cleaned"] == 2
    assert body["vinted_listings_deleted"] == 0
    assert [path for path in present if path.exists()] == []

    assert client.get(f"{PRODUCTS}/{seeded.product_id}").status_code == 404
    assert client.get(PRODUCTS).json()["total"] == 0
    assert client.get(QUEUE).json()["items"] == []

    sku = _sku_state(db_session, seeded.sku_code)
    assert sku.status is SkuStatus.GENERATED
    assert sku.assigned_at is None


def test_a_freed_sku_can_be_scanned_again(client, inbox: Path, db_session: Session) -> None:
    """The label is a physical sticker, so resetting the SKU is what makes it reusable."""
    seeded = make_product(client, inbox)
    assert client.delete(f"{PRODUCTS}/{seeded.product_id}").status_code == 200

    write_photo(
        inbox / "rescan-label.jpg",
        qr_code=seeded.sku_code,
        captured_at="2026:08:13 09:00:00",
        tint=41,
    )
    write_photo(inbox / "rescan-shot.jpg", captured_at="2026:08:13 09:00:30", tint=42)

    scan = client.post("/api/v1/ingest/scan", json=None)

    assert scan.status_code == 200, scan.text
    assert scan.json()["counts"]["products_created"] == 1
    listed = client.get(PRODUCTS).json()
    assert listed["total"] == 1
    again = listed["items"][0]
    assert again["sku_code"] == seeded.sku_code
    assert again["status"] == "DRAFT"
    assert again["active_photo_count"] == 1

    sku = _sku_state(db_session, seeded.sku_code)
    assert sku.status is SkuStatus.ASSIGNED
    assert sku.assigned_at is not None


@pytest.mark.parametrize(
    "status",
    [
        ProductStatus.APPROVED,
        ProductStatus.PUBLISHING,
        ProductStatus.PUBLISH_FAILED,
        ProductStatus.PUBLISHED,
        ProductStatus.SOLD,
        ProductStatus.ENDED,
        ProductStatus.ARCHIVED,
    ],
)
def test_only_a_draft_can_be_deleted(
    client, inbox: Path, db_session: Session, status: ProductStatus
) -> None:
    """Every other status is a promise to a marketplace or a record of what happened."""
    seeded = make_product(client, inbox)
    _set_status(db_session, seeded.product_id, status)

    response = client.delete(f"{PRODUCTS}/{seeded.product_id}")

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_STATUS_TRANSITION"
    assert error["details"]["status"] == status.value
    assert error["details"]["expected"] == "DRAFT"
    assert detail(client, seeded.product_id)["status"] == status.value
    assert _sku_state(db_session, seeded.sku_code).status is SkuStatus.ASSIGNED


def test_a_draft_with_an_ebay_trail_cannot_be_deleted(
    client, inbox: Path, db_session: Session
) -> None:
    """An offer id or a mirrored listing row both mean eBay already has the item."""
    offered = make_product(client, inbox)
    listed = make_product(client, inbox)

    product = db_session.get(Product, offered.product_id)
    assert product is not None
    product.ebay_offer_id = "OFFER-1"
    db_session.add(
        ProductListing(
            product_id=listed.product_id,
            marketplace_id="EBAY_GB",
            ebay_offer_id="OFFER-2",
            offer_status=OfferStatus.CREATED,
            quantity=1,
        )
    )
    db_session.commit()

    for seeded in (offered, listed):
        response = client.delete(f"{PRODUCTS}/{seeded.product_id}")

        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "DRAFT_HAS_EBAY_PRESENCE"
        assert detail(client, seeded.product_id)["status"] == "DRAFT"
        assert _sku_state(db_session, seeded.sku_code).status is SkuStatus.ASSIGNED


def test_a_local_vinted_draft_goes_with_the_draft_but_a_pushed_one_blocks_it(
    client, inbox: Path, db_session: Session
) -> None:
    """Local-only rows are not left orphaned; a pushed one lives outside the database."""
    local = make_product(client, inbox)
    pushed = make_product(client, inbox)

    keep = VintedListing(
        product_id=local.product_id,
        sku_code=local.sku_code,
        status=VintedListingStatus.LOCAL,
    )
    sent = VintedListing(
        product_id=pushed.product_id,
        sku_code=pushed.sku_code,
        status=VintedListingStatus.PENDING,
        dotb_item_id="dotb-1",
    )
    db_session.add_all([keep, sent])
    db_session.commit()
    keep_id, sent_id = keep.id, sent.id

    blocked = client.delete(f"{PRODUCTS}/{pushed.product_id}")

    assert blocked.status_code == 409, blocked.text
    error = blocked.json()["error"]
    assert error["code"] == "DRAFT_HAS_VINTED_PRESENCE"
    assert error["details"]["listing_ids"] == [sent_id]
    assert detail(client, pushed.product_id)["status"] == "DRAFT"

    deleted = client.delete(f"{PRODUCTS}/{local.product_id}")

    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["vinted_listings_deleted"] == 1
    db_session.expire_all()
    assert db_session.get(VintedListing, keep_id) is None
    assert db_session.get(VintedListing, sent_id) is not None


def test_deleting_an_unknown_draft_is_a_404(client, inbox: Path) -> None:
    assert client.delete(f"{PRODUCTS}/999999").status_code == 404

    seeded = make_product(client, inbox)
    assert client.delete(f"{PRODUCTS}/{seeded.product_id}").status_code == 200
    assert client.delete(f"{PRODUCTS}/{seeded.product_id}").status_code == 404
