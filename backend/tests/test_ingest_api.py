"""HTTP contract for ingestion (PLAN.md §4.3): scan, status, runs, orphans and media.

The API is exercised through the real app and the real pipeline — the photos behind
these requests are genuine JPEGs with genuine QR symbols, so a green test means the
label-first workflow works end to end over HTTP.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path

import pytest
from app.core.config import get_settings
from app.core.paths import get_data_paths
from app.db.base import get_session_factory
from app.db.enums import PhotoStatus, ProductStatus
from app.models.ingestion import IngestionRun
from app.models.photo import Photo
from app.models.product import Product
from app.services import image_service, ingest_service
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from photo_factory import write_photo
from product_factory import (
    DEFAULT_BRAND,
    DEFAULT_CATEGORY_ID,
    DEFAULT_CONDITION,
    DEFAULT_DESCRIPTION,
    DEFAULT_PRICE_CENTS,
    DEFAULT_TITLE,
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def issue_codes(client, count: int = 2) -> list[str]:
    """Issue real SKU codes through the public API (labels the scanner can match)."""
    response = client.post("/api/v1/skus/batches", json={"count": count})
    assert response.status_code == 201, response.text
    return [sku["code"] for sku in response.json()["skus"]]


def scan(client, **payload) -> dict:
    response = client.post("/api/v1/ingest/scan", json=payload or None)
    assert response.status_code == 200, response.text
    return response.json()


def photo_rows() -> list[Photo]:
    with get_session_factory()() as session:
        return list(session.scalars(select(Photo).order_by(Photo.sort_index, Photo.id)))


def test_scan_endpoint_ingests_the_inbox(client, inbox: Path) -> None:
    first, second = issue_codes(client)
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)
    write_photo(inbox / "IMG_0003.jpg", qr_code=second, captured_at="2026:08:12 10:00:08")
    write_photo(inbox / "IMG_0004.jpg", captured_at="2026:08:12 10:00:12", tint=8)

    body = scan(client)

    assert body["trigger"] == "MANUAL"
    assert body["status"] == "COMPLETED"
    assert body["dry_run"] is False
    assert body["run_id"] is not None
    assert body["counts"] == {
        "files_seen": 4,
        "files_processed": 4,
        "photos_linked": 2,
        "photos_orphaned": 0,
        "products_created": 2,
        "duplicates_skipped": 0,
        "error_count": 0,
    }
    ingested = [item for item in body["details"] if item["action"] == "ingested"]
    assert [item["status"] for item in ingested] == [
        "EXCLUDED",
        "INGESTED",
        "EXCLUDED",
        "INGESTED",
    ]
    assert [item["is_primary"] for item in ingested] == [False, True, False, True]
    assert ingested[0]["qr_code"] == first
    assert ingested[1]["qr_code"] is None
    assert ingested[1]["captured_at_source"] == "EXIF"
    assert all(item["photo_id"] for item in ingested)
    assert list(inbox.iterdir()) == []


def test_scan_reports_orphans_and_unknown_labels(client, inbox: Path) -> None:
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    write_photo(inbox / "IMG_0002.jpg", qr_code="SKU-9999", captured_at="2026:08:12 09:00:04")

    body = scan(client)

    assert body["counts"]["photos_orphaned"] == 2
    assert body["counts"]["products_created"] == 0
    orphans = [item for item in body["details"] if item["action"] == "orphan"]
    assert [item["message"] for item in orphans] == [
        "no QR label seen yet",
        "QR code 'SKU-9999' does not match any SKU code",
    ]
    status = client.get("/api/v1/ingest/status").json()
    assert status["orphan_count"] == 2


def test_dry_run_scans_without_writing(client, inbox: Path) -> None:
    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)

    body = scan(client, dry_run=True)

    assert body["dry_run"] is True
    assert body["run_id"] is None
    assert body["counts"]["photos_linked"] == 1
    assert body["counts"]["products_created"] == 1
    assert photo_rows() == []
    assert client.get("/api/v1/ingest/runs").json()["total"] == 0
    # The plans are identical, so the real scan still finds both files.
    assert scan(client)["counts"]["files_processed"] == 2


def test_a_replayed_photo_is_drained_from_the_inbox(client, inbox: Path) -> None:
    """A duplicate drop (Syncthing re-download) must not stay queued forever."""
    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    replay = (inbox / "IMG_0001.jpg").read_bytes()
    scan(client)

    (inbox / "IMG_0001.jpg").write_bytes(replay)
    body = scan(client)

    assert body["counts"]["duplicates_skipped"] == 1
    assert body["counts"]["files_processed"] == 0
    assert [item["inbox_removed"] for item in body["details"]] == [True]
    assert list(inbox.iterdir()) == []
    assert client.get("/api/v1/ingest/status").json()["inbox_files"] == 0
    assert len(photo_rows()) == 1


def test_scan_returns_409_while_another_scan_holds_the_lock(client) -> None:
    with ingest_service._SCAN_LOCK:
        response = client.post("/api/v1/ingest/scan")

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "INGEST_SCAN_IN_PROGRESS"
    assert "already running" in error["message"]


def test_status_endpoint_summarises_the_inbox(client, inbox: Path) -> None:
    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    write_photo(inbox / "IMG_0002.jpg", qr_code=first, captured_at="2026:08:12 09:00:04")
    before = client.get("/api/v1/ingest/status").json()
    assert before["inbox_files"] == 2
    assert before["orphan_count"] == 0
    assert before["scanning"] is False
    assert before["latest_run"] is None
    assert before["inbox_dir"].endswith("inbox")
    assert before["watcher"]["running"] is False
    assert before["watcher"]["inbox_dir"].endswith("inbox")

    scan(client)

    after = client.get("/api/v1/ingest/status").json()
    assert after["inbox_files"] == 0
    assert after["orphan_count"] == 1
    assert after["latest_run"]["files_seen"] == 2
    assert after["latest_run"]["photos_orphaned"] == 1
    assert after["latest_run"]["trigger"] == "MANUAL"


def test_run_history_and_detail(client, inbox: Path) -> None:
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    first_run = scan(client)["run_id"]
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 09:05:00", tint=-8)
    second_run = scan(client)["run_id"]

    page = client.get("/api/v1/ingest/runs").json()
    assert page["total"] == 2
    assert page["page"] == 1 and page["page_size"] == 20
    assert [run["id"] for run in page["items"]] == [second_run, first_run]

    detail = client.get(f"/api/v1/ingest/runs/{first_run}").json()
    assert detail["id"] == first_run
    assert detail["status"] == "COMPLETED"
    assert detail["details"]["items"][0]["action"] in {"orphan", "ingested"}
    assert detail["details"]["items"][0]["file"] == "IMG_0001.jpg"

    missing = client.get("/api/v1/ingest/runs/9999")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "INGEST_RUN_NOT_FOUND"


def test_orphan_tray_lists_and_reassigns(client, inbox: Path) -> None:
    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    scan(client)

    tray = client.get("/api/v1/ingest/orphans").json()
    assert tray["total"] == 1
    orphan = tray["items"][0]
    assert orphan["status"] == "ORPHAN"
    assert orphan["product_id"] is None
    stored = next(photo for photo in photo_rows() if photo.id == orphan["id"])
    # Both URLs carry the photo's content version: photo ids are recycled, so the id alone
    # is not a safe cache key for the browser.
    assert orphan["thumbnail_url"] == (
        f"/api/v1/media/photos/{orphan['id']}?size=thumb&v={stored.media_version}"
    )
    assert orphan["image_url"] == (
        f"/api/v1/media/photos/{orphan['id']}?size=full&v={stored.media_version}"
    )

    response = client.post(
        f"/api/v1/ingest/orphans/{orphan['id']}/assign", json={"sku_code": first}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sku_code"] == first
    assert body["is_primary"] is True
    assert body["product_created"] is True
    assert body["photo"]["status"] == "INGESTED"
    assert body["photo"]["stored_path"] == f"{first}/01.jpg"
    assert body["photo"]["product_id"] == body["product_id"]

    assert client.get("/api/v1/ingest/orphans").json()["total"] == 0
    assert client.get("/api/v1/ingest/status").json()["orphan_count"] == 0


def test_assignment_rejects_bad_targets(client, inbox: Path) -> None:
    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    scan(client)
    orphan_id = client.get("/api/v1/ingest/orphans").json()["items"][0]["id"]
    url = f"/api/v1/ingest/orphans/{orphan_id}/assign"

    no_target = client.post(url, json={})
    assert no_target.status_code == 422
    assert no_target.json()["error"]["code"] == "VALIDATION_ERROR"

    unknown_photo = client.post("/api/v1/ingest/orphans/9999/assign", json={"sku_code": first})
    assert unknown_photo.status_code == 404
    assert unknown_photo.json()["error"]["code"] == "PHOTO_NOT_FOUND"

    unknown_sku = client.post(url, json={"sku_code": "NOPE-0001"})
    assert unknown_sku.status_code == 404
    assert unknown_sku.json()["error"]["code"] == "SKU_NOT_FOUND"

    unknown_product = client.post(url, json={"product_id": 4242})
    assert unknown_product.status_code == 404
    assert unknown_product.json()["error"]["code"] == "PRODUCT_NOT_FOUND"

    # Nothing was consumed by the failed attempts.
    assert client.get("/api/v1/ingest/orphans").json()["total"] == 1


def test_void_sku_cannot_receive_an_orphan(client, inbox: Path) -> None:
    first, second = issue_codes(client)
    assert client.post(f"/api/v1/skus/{second}/void").status_code == 200
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    scan(client)
    orphan_id = client.get("/api/v1/ingest/orphans").json()["items"][0]["id"]

    response = client.post(f"/api/v1/ingest/orphans/{orphan_id}/assign", json={"sku_code": second})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SKU_VOID"
    assert first  # the other code is untouched and still usable


def test_reassigning_an_attached_photo_returns_409(client, inbox: Path) -> None:
    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)
    scan(client)
    attached = photo_rows()[1]

    response = client.post(f"/api/v1/ingest/orphans/{attached.id}/assign", json={"sku_code": first})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "PHOTO_ALREADY_ASSIGNED"


# --------------------------------------------------------------------------- #
# Media
# --------------------------------------------------------------------------- #
def _seeded_photo(client, inbox: Path) -> Photo:
    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)
    scan(client)
    return photo_rows()[1]


def test_media_serves_thumbnail_and_full_size(client, inbox: Path) -> None:
    photo = _seeded_photo(client, inbox)
    paths = get_data_paths()

    thumb = client.get(f"/api/v1/media/photos/{photo.id}")
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/jpeg"
    # Edits rewrite the pixels in place and a deleted draft frees its photo ids for reuse, so
    # the browser must revalidate every time and the ETag pins the exact bytes: photo id,
    # size, revision, content hash and the on-disk file size.
    assert thumb.headers["cache-control"] == "private, max-age=0, must-revalidate"
    derived = image_service.thumbnail_file(paths, photo.id)
    assert thumb.headers["etag"] == (
        f'"photo-{photo.id}-thumb-{photo.revision}-{photo.sha256[:16]}-'
        f'{derived.stat().st_size}"'
    )
    fresh = client.get(
        f"/api/v1/media/photos/{photo.id}",
        headers={"If-None-Match": thumb.headers["etag"]},
    )
    assert fresh.status_code == 304
    assert fresh.content == b""
    assert fresh.headers["etag"] == thumb.headers["etag"]
    stale = client.get(
        f"/api/v1/media/photos/{photo.id}",
        headers={"If-None-Match": '"photo-1-thumb-999"'},
    )
    assert stale.status_code == 200
    # Inline: a thumbnail must render in a tab, not trigger a download.
    assert thumb.headers["content-disposition"].startswith("inline")
    assert thumb.content.startswith(b"\xff\xd8\xff")
    limit = get_settings().thumbnail_max_dimension
    with Image.open(io.BytesIO(thumb.content)) as derived:
        assert max(derived.size) <= limit

    full = client.get(f"/api/v1/media/photos/{photo.id}?size=full")
    assert full.status_code == 200
    assert full.content.startswith(b"\xff\xd8\xff")
    assert len(full.content) > len(thumb.content)
    assert full.content == (paths.processed / photo.stored_path).read_bytes()
    with Image.open(io.BytesIO(full.content)) as archived:
        assert archived.size == (photo.width, photo.height)

    assert client.get(f"/api/v1/media/photos/{photo.id}?size=huge").status_code == 422


def test_media_rejects_unknown_photo(client) -> None:
    response = client.get("/api/v1/media/photos/424242")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "PHOTO_NOT_FOUND"


def test_media_falls_back_to_the_archive_copy(client, inbox: Path) -> None:
    photo = _seeded_photo(client, inbox)
    paths = get_data_paths()
    thumbnail = image_service.thumbnail_file(paths, photo.id)
    assert thumbnail.is_file()

    thumbnail.unlink()  # simulate a lost derivation

    response = client.get(f"/api/v1/media/photos/{photo.id}?size=thumb")
    assert response.status_code == 200
    assert response.content == (paths.processed / photo.stored_path).read_bytes()


def test_media_reports_a_missing_file(client, inbox: Path) -> None:
    photo = _seeded_photo(client, inbox)
    paths = get_data_paths()
    image_service.thumbnail_file(paths, photo.id).unlink()
    (paths.processed / photo.stored_path).unlink()

    response = client.get(f"/api/v1/media/photos/{photo.id}?size=full")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "PHOTO_FILE_MISSING"


def test_media_revalidates_when_a_photo_id_is_recycled(client, inbox: Path) -> None:
    """A deleted draft frees its photo ids; the recycled id must never answer ``304``.

    ``photos.id`` is a plain SQLite rowid alias (no ``AUTOINCREMENT``), so hard-deleting a
    draft hands its ids straight to the next ingest — at ``revision = 0``. When the validator
    was only ``photo-{id}-{size}-{revision}``, the browser's ``If-None-Match`` from the
    deleted photo still matched the replacement and the queue kept painting the old bytes.
    """
    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    scan(client)
    product_id = client.get("/api/v1/products").json()["items"][0]["id"]
    (doomed,) = photo_rows()

    stale = client.get(f"/api/v1/media/photos/{doomed.id}?size=full")
    assert stale.status_code == 200
    old_etag = stale.headers["etag"]
    old_bytes = stale.content

    deleted = client.delete(f"/api/v1/products/{product_id}")
    assert deleted.status_code == 200, deleted.text
    assert photo_rows() == []

    # Different pixels, no label: the ingest recycles the id the delete just freed.
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:08", tint=14)
    scan(client)
    (replacement,) = photo_rows()
    assert replacement.id == doomed.id
    assert replacement.revision == 0
    assert replacement.sha256 != doomed.sha256

    response = client.get(
        f"/api/v1/media/photos/{doomed.id}?size=full",
        headers={"If-None-Match": old_etag},
    )

    assert response.status_code == 200
    assert response.headers["etag"] != old_etag
    assert response.content != old_bytes
    assert response.content.startswith(b"\xff\xd8\xff")


# --------------------------------------------------------------------------- #
# Watcher control
# --------------------------------------------------------------------------- #
def test_watcher_can_be_started_and_stopped_over_http(client) -> None:
    started = client.post("/api/v1/ingest/watcher/start")
    assert started.status_code == 200, started.text
    assert started.json()["running"] is True
    assert started.json()["started_at"] is not None
    assert client.get("/api/v1/ingest/status").json()["watcher"]["running"] is True

    # Starting twice is harmless: the second call reports the same running watcher.
    assert client.post("/api/v1/ingest/watcher/start").status_code == 200

    stopped = client.post("/api/v1/ingest/watcher/stop")
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["running"] is False
    assert stopped.json()["started_at"] is None
    assert client.get("/api/v1/ingest/status").json()["watcher"]["running"] is False


# --------------------------------------------------------------------------- #
# Orphan deletion
# --------------------------------------------------------------------------- #
def artifact_paths(photo: Photo) -> tuple[Path, Path, Path]:
    """The archive copy, thumbnail and vision copy a deleted photo must stop leaving behind."""
    paths = get_data_paths()
    return (
        paths.processed / photo.stored_path,
        image_service.thumbnail_file(paths, photo.id),
        image_service.ai_file(paths, photo.id),
    )


def test_delete_orphan_removes_row_and_files(client, inbox: Path) -> None:
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 09:00:04", tint=-8)
    scan(client)
    doomed, survivor = photo_rows()
    gone = artifact_paths(doomed)
    kept = artifact_paths(survivor)
    assert all(path.is_file() for path in gone + kept)

    response = client.delete(f"/api/v1/ingest/orphans/{doomed.id}")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "deleted_ids": [doomed.id],
        "deleted_count": 1,
        "remaining_count": 1,
    }
    assert not any(path.exists() for path in gone)
    assert all(path.is_file() for path in kept)
    assert [photo.id for photo in photo_rows()] == [survivor.id]
    tray = client.get("/api/v1/ingest/orphans").json()
    assert tray["total"] == 1
    assert [item["id"] for item in tray["items"]] == [survivor.id]
    assert client.get("/api/v1/ingest/status").json()["orphan_count"] == 1
    assert client.get("/api/v1/stats").json()["orphan_photos"] == 1
    assert client.get(f"/api/v1/media/photos/{doomed.id}").status_code == 404


def test_deleting_the_last_orphan_removes_the_unassigned_folder(client, inbox: Path) -> None:
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    scan(client)
    (orphan,) = photo_rows()
    paths = get_data_paths()
    assert paths.unassigned_photos.is_dir()

    response = client.delete(f"/api/v1/ingest/orphans/{orphan.id}")

    assert response.status_code == 200, response.text
    assert response.json()["remaining_count"] == 0
    assert not paths.unassigned_photos.exists()
    assert client.get("/api/v1/ingest/orphans").json() == {"items": [], "total": 0}
    assert client.get("/api/v1/ingest/status").json()["orphan_count"] == 0
    assert client.get("/api/v1/stats").json()["orphan_photos"] == 0


def test_delete_orphan_rejects_attached_label_and_unknown_photos(client, inbox: Path) -> None:
    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)
    scan(client)
    label, attached = photo_rows()
    assert label.status is PhotoStatus.EXCLUDED
    assert attached.status is PhotoStatus.INGESTED

    for photo in (label, attached):
        before = artifact_paths(photo)
        response = client.delete(f"/api/v1/ingest/orphans/{photo.id}")
        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["code"] == "PHOTO_NOT_AN_ORPHAN"
        assert error["details"]["photo_id"] == photo.id
        assert error["details"]["status"] == photo.status.value
        assert all(path.is_file() for path in before)

    assert [photo.id for photo in photo_rows()] == [label.id, attached.id]
    assert client.get("/api/v1/ingest/orphans").json()["total"] == 0

    unknown = client.delete("/api/v1/ingest/orphans/9999")
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "PHOTO_NOT_FOUND"



def test_bulk_delete_orphans(client, inbox: Path) -> None:
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 09:00:04", tint=-8)
    write_photo(inbox / "IMG_0003.jpg", captured_at="2026:08:12 09:00:08", tint=8)
    scan(client)
    orphans = photo_rows()
    assert len(orphans) == 3

    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0004.jpg", qr_code=first, captured_at="2026:08:13 10:00:00")
    write_photo(inbox / "IMG_0005.jpg", captured_at="2026:08:13 10:00:04", tint=-8)
    scan(client)
    product_photos = [photo for photo in photo_rows() if photo.product_id is not None]
    assert len(product_photos) == 2

    chosen = orphans[:2]
    survivor = orphans[2]
    gone = [artifact_paths(photo) for photo in chosen]
    kept = [artifact_paths(photo) for photo in (survivor, *product_photos)]
    assert all(path.is_file() for group in gone for path in group)

    response = client.post(
        "/api/v1/ingest/orphans/bulk-delete",
        json={"photo_ids": [photo.id for photo in chosen]},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert sorted(body["deleted_ids"]) == sorted(photo.id for photo in chosen)
    assert body["deleted_count"] == 2
    assert body["remaining_count"] == 1
    assert not any(path.exists() for group in gone for path in group)
    assert all(path.is_file() for group in kept for path in group)
    assert {photo.id for photo in photo_rows()} == {
        survivor.id,
        *(photo.id for photo in product_photos),
    }
    tray = client.get("/api/v1/ingest/orphans").json()
    assert tray["total"] == 1
    assert [item["id"] for item in tray["items"]] == [survivor.id]
    assert client.get("/api/v1/ingest/status").json()["orphan_count"] == 1


def test_bulk_delete_is_all_or_nothing(client, inbox: Path) -> None:
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    scan(client)
    (orphan,) = photo_rows()

    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0002.jpg", qr_code=first, captured_at="2026:08:13 10:00:00")
    scan(client)
    attached = next(photo for photo in photo_rows() if photo.product_id is not None)
    orphan_files = artifact_paths(orphan)
    attached_files = artifact_paths(attached)
    assert orphan.product_id is None and attached.product_id is not None

    mixed = client.post(
        "/api/v1/ingest/orphans/bulk-delete",
        json={"photo_ids": [orphan.id, attached.id]},
    )
    assert mixed.status_code == 409, mixed.text
    error = mixed.json()["error"]
    assert error["code"] == "PHOTO_NOT_AN_ORPHAN"
    assert error["details"]["photo_ids"] == [attached.id]
    assert all(path.is_file() for path in orphan_files + attached_files)
    assert {photo.id for photo in photo_rows()} == {orphan.id, attached.id}

    missing = client.post(
        "/api/v1/ingest/orphans/bulk-delete",
        json={"photo_ids": [orphan.id, 9999]},
    )
    assert missing.status_code == 404, missing.text
    error = missing.json()["error"]
    assert error["code"] == "PHOTO_NOT_FOUND"
    assert error["details"]["missing_ids"] == [9999]
    assert all(path.is_file() for path in orphan_files)

    empty = client.post("/api/v1/ingest/orphans/bulk-delete", json={"photo_ids": []})
    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "VALIDATION_ERROR"
    assert client.get("/api/v1/ingest/orphans").json()["total"] == 1



def test_clear_all_orphans(client, inbox: Path) -> None:
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 09:00:04", tint=-8)
    scan(client)
    orphans = photo_rows()
    assert len(orphans) == 2

    (first,) = issue_codes(client, count=1)
    write_photo(inbox / "IMG_0003.jpg", qr_code=first, captured_at="2026:08:13 10:00:00")
    write_photo(inbox / "IMG_0004.jpg", captured_at="2026:08:13 10:00:04", tint=-8)
    scan(client)
    product_photos = [photo for photo in photo_rows() if photo.product_id is not None]
    assert len(product_photos) == 2

    paths = get_data_paths()
    gone = [artifact_paths(photo) for photo in orphans]
    kept = [artifact_paths(photo) for photo in product_photos]

    response = client.delete("/api/v1/ingest/orphans")

    assert response.status_code == 200, response.text
    body = response.json()
    assert sorted(body["deleted_ids"]) == sorted(photo.id for photo in orphans)
    assert body["deleted_count"] == 2
    assert body["remaining_count"] == 0
    assert not any(path.exists() for group in gone for path in group)
    assert all(path.is_file() for group in kept for path in group)
    assert not paths.unassigned_photos.exists()
    assert {photo.id for photo in photo_rows()} == {photo.id for photo in product_photos}
    assert client.get("/api/v1/ingest/orphans").json() == {"items": [], "total": 0}
    assert client.get("/api/v1/ingest/status").json()["orphan_count"] == 0
    assert client.get("/api/v1/stats").json()["orphan_photos"] == 0

    again = client.delete("/api/v1/ingest/orphans")
    assert again.status_code == 200
    assert again.json() == {"deleted_ids": [], "deleted_count": 0, "remaining_count": 0}


def test_orphan_files_survive_a_failed_commit(client, inbox: Path, monkeypatch) -> None:
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    scan(client)
    (orphan,) = photo_rows()
    files = artifact_paths(orphan)

    def boom(self) -> None:
        raise RuntimeError("commit failed")

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", boom)
        with pytest.raises(RuntimeError, match="commit failed"):
            client.delete(f"/api/v1/ingest/orphans/{orphan.id}")

    assert all(path.is_file() for path in files)
    assert [photo.id for photo in photo_rows()] == [orphan.id]
    assert client.get("/api/v1/ingest/status").json()["orphan_count"] == 1


# --------------------------------------------------------------------------- #
# Duplicate matches and "Allow to orphans"
# --------------------------------------------------------------------------- #
#: The fields approval needs, so a seeded product can reach ``APPROVED`` through the API.
APPROVABLE = {
    "title": DEFAULT_TITLE,
    "price_cents": DEFAULT_PRICE_CENTS,
    "condition_code": DEFAULT_CONDITION,
    "category_id": DEFAULT_CATEGORY_ID,
    "brand": DEFAULT_BRAND,
    "description": DEFAULT_DESCRIPTION,
}


@dataclass(frozen=True, slots=True)
class DuplicateSeed:
    """A labelled product whose photo was dropped twice, so the second scan skips a duplicate."""

    sku_code: str
    product_id: int
    #: The listing photo the duplicate collided with.
    photo_id: int
    #: The run that skipped the replayed file (it has exactly one audit line, at index 0).
    duplicate_run_id: int
    ingest_run_id: int
    #: Exact bytes of the listing photo, for tests that re-drop it yet again.
    payload: bytes
    #: Exact bytes of the QR label shot (a ``EXCLUDED`` boundary photo).
    label_payload: bytes


def seed_duplicate(
    client, inbox: Path, *, extra_shots: int = 0, replay_name: str = "PXL_REPLAY.jpg"
) -> DuplicateSeed:
    """Ingest a labelled product, then replay its first photo so the next scan dedupes it."""
    (code,) = issue_codes(client, count=1)
    label = write_photo(inbox / "IMG_0001.jpg", qr_code=code, captured_at="2026:08:12 10:00:00")
    shot = write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)
    label_payload, payload = label.read_bytes(), shot.read_bytes()
    for index in range(extra_shots):
        write_photo(
            inbox / f"IMG_{index + 3:04d}.jpg",
            captured_at=f"2026:08:12 10:00:{8 + 4 * index:02d}",
            tint=4 + index,
        )
    ingest_run_id = scan(client)["run_id"]

    (inbox / replay_name).write_bytes(payload)
    body = scan(client)
    assert body["counts"]["duplicates_skipped"] == 1

    matched = next(row for row in photo_rows() if row.filename == "IMG_0002.jpg")
    assert matched.product_id is not None
    return DuplicateSeed(
        sku_code=code,
        product_id=matched.product_id,
        photo_id=matched.id,
        duplicate_run_id=body["run_id"],
        ingest_run_id=ingest_run_id,
        payload=payload,
        label_payload=label_payload,
    )


def run_files(client, run_id: int) -> list[dict]:
    """``GET /api/v1/ingest/runs/{id}/files`` — the audit trail with duplicates resolved."""
    response = client.get(f"/api/v1/ingest/runs/{run_id}/files")
    assert response.status_code == 200, response.text
    return response.json()["items"]


def allow_orphan(client, run_id: int, file_index: int = 0, **params):
    """``POST .../allow-orphan`` for one audit line of a run."""
    return client.post(
        f"/api/v1/ingest/runs/{run_id}/files/{file_index}/allow-orphan", params=params or None
    )


def test_duplicate_entries_record_the_matched_photo(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)
    stored = next(photo for photo in photo_rows() if photo.id == seed.photo_id)

    entry = client.get(f"/api/v1/ingest/runs/{seed.duplicate_run_id}").json()["details"]["items"][0]

    assert entry["action"] == "duplicate"
    assert entry["inbox_removed"] is True
    assert entry["sha256"] == stored.sha256
    assert entry["matched_photo_id"] == seed.photo_id
    assert entry["matched_product_id"] == seed.product_id
    assert entry["matched_sku_code"] == seed.sku_code
    assert entry["matched_photo_status"] == "INGESTED"
    assert entry["matched_product_status"] == "DRAFT"
    assert entry["matched_file_present"] is True

    (line,) = run_files(client, seed.duplicate_run_id)
    assert line["index"] == 0
    assert line["file"] == "PXL_REPLAY.jpg"
    assert line["action"] == "duplicate"
    assert line["sha256"] == stored.sha256
    assert line["matched_photo_id"] == seed.photo_id
    assert line["matched_thumbnail_url"] == (
        f"/api/v1/media/photos/{seed.photo_id}?size=thumb&v={stored.media_version}"
    )
    assert line["matched_sku_code"] == seed.sku_code
    assert line["matched_label"] == f"{seed.sku_code} · INGESTED · DRAFT"
    assert line["matched_slot"] == "photo 1 of 1"
    assert line["source"] == "archive"
    assert line["can_allow_orphan"] is True
    assert line["requires_archive_confirmation"] is False
    assert line["already_orphaned"] is False
    assert line["reason"] is None

    # The ingest run's own lines carry no match: only a duplicate has one to resolve.
    ingested = run_files(client, seed.ingest_run_id)
    assert [item["action"] for item in ingested] == ["ingested", "ingested"]
    assert {item["matched_photo_id"] for item in ingested} == {None}
    assert {item["can_allow_orphan"] for item in ingested} == {False}


def test_allow_orphan_parks_the_duplicate_in_the_tray(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)
    paths = get_data_paths()
    before = next(photo for photo in photo_rows() if photo.id == seed.photo_id)
    archive = paths.processed / before.stored_path
    assert archive.is_file()

    response = allow_orphan(client, seed.duplicate_run_id)

    assert response.status_code == 200, response.text
    body = response.json()
    after = next(photo for photo in photo_rows() if photo.id == seed.photo_id)
    # Same row, same bytes, same cache token: only where it lives changed.
    assert after.id == seed.photo_id
    assert after.sha256 == before.sha256
    assert after.revision == before.revision == 0
    assert after.status is PhotoStatus.ORPHAN
    assert after.product_id is None
    assert after.sort_index == 0
    assert after.is_primary is False
    assert after.stored_path == (
        f"_unassigned/{after.captured_at:%Y%m%d-%H%M%S}-{after.sha256[:8]}.jpg"
    )
    assert body["photo"]["id"] == seed.photo_id
    assert body["photo"]["stored_path"] == after.stored_path
    assert body["photo"]["status"] == "ORPHAN"
    assert body["previous_photo_status"] == "INGESTED"
    assert body["previous_product_id"] == seed.product_id
    assert body["previous_sku_code"] == seed.sku_code
    assert body["previous_product_status"] == "DRAFT"
    assert body["detached"] is True
    assert body["already_orphaned"] is False
    assert body["sourced_from"] == "archive"
    assert body["product_photo_count"] == 0
    assert body["product_unapproved"] is False
    assert body["orphan_count"] == 1

    # The archive copy moved (not copied) and its derivations stayed where they were.
    assert not archive.exists()
    assert (paths.processed / after.stored_path).is_file()
    assert image_service.thumbnail_file(paths, seed.photo_id).is_file()
    assert image_service.ai_file(paths, seed.photo_id).is_file()

    tray = client.get("/api/v1/ingest/orphans").json()
    assert [item["id"] for item in tray["items"]] == [seed.photo_id]
    assert tray["total"] == 1
    assert client.get("/api/v1/ingest/status").json()["orphan_count"] == 1

    detail = client.get(f"/api/v1/products/{seed.product_id}").json()
    assert detail["photos"] == []
    # Only the QR label shot is left in the product's photo set.
    assert [photo["is_qr_boundary"] for photo in detail["excluded_photos"]] == [True]

    # The same audit line now reports the parked photo instead of a product slot.
    (line,) = run_files(client, seed.duplicate_run_id)
    assert line["matched_photo_status"] == "ORPHAN"
    assert line["matched_label"] == "Orphan Tray"
    assert line["matched_product_id"] is None
    assert line["matched_slot"] is None
    assert line["already_orphaned"] is True
    assert line["can_allow_orphan"] is False
    assert line["reason"] == "Already in the Orphan Tray."


def test_allow_orphan_is_idempotent(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)
    assert allow_orphan(client, seed.duplicate_run_id).status_code == 200
    rows_before = len(photo_rows())

    again = allow_orphan(client, seed.duplicate_run_id)

    assert again.status_code == 200, again.text
    body = again.json()
    assert body["already_orphaned"] is True
    assert body["detached"] is False
    assert body["photo"]["id"] == seed.photo_id
    assert body["photo"]["status"] == "ORPHAN"
    assert body["orphan_count"] == 1
    assert len(photo_rows()) == rows_before
    assert [
        photo.id for photo in photo_rows() if photo.status is PhotoStatus.ORPHAN
    ] == [seed.photo_id]


def test_allow_orphan_requires_a_duplicate_entry(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)

    not_duplicate = allow_orphan(client, seed.ingest_run_id, 0)
    assert not_duplicate.status_code == 409
    assert not_duplicate.json()["error"]["code"] == "FILE_NOT_A_DUPLICATE"

    missing_index = allow_orphan(client, seed.duplicate_run_id, 5)
    assert missing_index.status_code == 404
    assert missing_index.json()["error"]["code"] == "INGEST_FILE_ENTRY_NOT_FOUND"

    unknown_run = allow_orphan(client, 9999)
    assert unknown_run.status_code == 404
    assert unknown_run.json()["error"]["code"] == "INGEST_RUN_NOT_FOUND"

    missing_files = client.get("/api/v1/ingest/runs/9999/files")
    assert missing_files.status_code == 404
    assert missing_files.json()["error"]["code"] == "INGEST_RUN_NOT_FOUND"

    kept = next(photo for photo in photo_rows() if photo.id == seed.photo_id)
    assert kept.status is PhotoStatus.INGESTED
    assert kept.product_id == seed.product_id


def test_allow_orphan_refuses_a_photo_on_a_live_listing(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)
    with get_session_factory()() as session:
        product = session.get(Product, seed.product_id)
        assert product is not None
        product.status = ProductStatus.PUBLISHED
        session.commit()

    (line,) = run_files(client, seed.duplicate_run_id)
    assert line["can_allow_orphan"] is False
    assert line["requires_archive_confirmation"] is False
    assert f"{seed.sku_code} is PUBLISHED" in line["reason"]

    response = allow_orphan(client, seed.duplicate_run_id, confirm_archived=True)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "PHOTO_ON_LIVE_PRODUCT"
    kept = next(photo for photo in photo_rows() if photo.id == seed.photo_id)
    assert kept.status is PhotoStatus.INGESTED
    assert kept.product_id == seed.product_id


def test_allow_orphan_needs_confirmation_for_an_archived_product(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)
    archived = client.post(f"/api/v1/products/{seed.product_id}/archive")
    assert archived.status_code == 200, archived.text

    (line,) = run_files(client, seed.duplicate_run_id)
    assert line["can_allow_orphan"] is True
    assert line["requires_archive_confirmation"] is True
    assert "ARCHIVED" in line["reason"]

    refused = allow_orphan(client, seed.duplicate_run_id)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "ARCHIVED_CONFIRM_REQUIRED"
    kept = next(photo for photo in photo_rows() if photo.id == seed.photo_id)
    assert kept.status is PhotoStatus.INGESTED

    confirmed = allow_orphan(client, seed.duplicate_run_id, confirm_archived=True)

    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["previous_product_status"] == "ARCHIVED"
    assert confirmed.json()["photo"]["status"] == "ORPHAN"
    assert confirmed.json()["orphan_count"] == 1
    # The archived product keeps its row; it just lost the photo.
    assert client.get(f"/api/v1/products/{seed.product_id}").json()["status"] == "ARCHIVED"


def test_allow_orphan_refuses_the_qr_label_shot(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)
    (inbox / "PXL_LABEL.jpg").write_bytes(seed.label_payload)
    body = scan(client)
    assert body["counts"]["duplicates_skipped"] == 1

    (line,) = run_files(client, body["run_id"])
    assert line["matched_photo_status"] == "EXCLUDED"
    assert "QR label" in line["reason"]
    assert line["can_allow_orphan"] is False
    assert line["matched_slot"] is None

    response = allow_orphan(client, body["run_id"])

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CANNOT_ORPHAN_LABEL_PHOTO"
    assert next(p for p in photo_rows() if p.id == seed.photo_id).status is PhotoStatus.INGESTED


def test_allow_orphan_reports_missing_bytes(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)
    paths = get_data_paths()
    stored = next(photo for photo in photo_rows() if photo.id == seed.photo_id)
    (paths.processed / stored.stored_path).unlink()

    (line,) = run_files(client, seed.duplicate_run_id)
    assert line["source"] == "missing"
    assert line["can_allow_orphan"] is False
    assert "no archive copy" in line["reason"]

    response = allow_orphan(client, seed.duplicate_run_id)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "PHOTO_BYTES_MISSING"
    kept = next(photo for photo in photo_rows() if photo.id == seed.photo_id)
    assert kept.status is PhotoStatus.INGESTED
    assert kept.product_id == seed.product_id


def test_allow_orphan_rebuilds_from_a_queued_inbox_original(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)
    paths = get_data_paths()
    stored = next(photo for photo in photo_rows() if photo.id == seed.photo_id)
    (paths.processed / stored.stored_path).unlink()
    requeued = inbox / "IMG_0002.jpg"
    requeued.write_bytes(seed.payload)

    (line,) = run_files(client, seed.duplicate_run_id)
    assert line["source"] == "inbox"
    assert line["can_allow_orphan"] is True

    response = allow_orphan(client, seed.duplicate_run_id)

    assert response.status_code == 200, response.text
    assert response.json()["sourced_from"] == "inbox"
    moved = paths.processed / response.json()["photo"]["stored_path"]
    assert moved.is_file()
    assert moved.stat().st_size > 0
    assert image_service.thumbnail_file(paths, seed.photo_id).is_file()

    # Those bytes now live in the archive, so the queued duplicate is spare and drains.
    body = scan(client)
    assert body["counts"]["duplicates_skipped"] == 1
    assert body["details"][0]["inbox_removed"] is True
    assert list(inbox.iterdir()) == []


def test_a_re_drop_after_allow_orphan_still_dedupes(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)
    assert allow_orphan(client, seed.duplicate_run_id).status_code == 200
    rows_before = len(photo_rows())

    (inbox / "PXL_AGAIN.jpg").write_bytes(seed.payload)
    body = scan(client)

    assert body["counts"]["duplicates_skipped"] == 1
    assert body["counts"]["photos_orphaned"] == 0
    assert body["counts"]["photos_linked"] == 0
    assert len(photo_rows()) == rows_before
    assert list(inbox.iterdir()) == []

    (line,) = run_files(client, body["run_id"])
    assert line["matched_photo_id"] == seed.photo_id
    assert line["matched_photo_status"] == "ORPHAN"
    assert line["matched_label"] == "Orphan Tray"
    assert line["already_orphaned"] is True
    assert line["can_allow_orphan"] is False
    assert line["source"] == "archive"


def test_allow_orphan_sends_an_approved_product_back_to_draft(client, inbox: Path) -> None:
    seed = seed_duplicate(client, inbox)
    patched = client.patch(f"/api/v1/products/{seed.product_id}", json=APPROVABLE)
    assert patched.status_code == 200, patched.text
    approved = client.post(f"/api/v1/products/{seed.product_id}/approve")
    assert approved.status_code == 200, approved.text

    response = allow_orphan(client, seed.duplicate_run_id)

    assert response.status_code == 200, response.text
    assert response.json()["previous_product_status"] == "APPROVED"
    assert response.json()["product_unapproved"] is True
    assert response.json()["product_photo_count"] == 0
    assert client.get(f"/api/v1/products/{seed.product_id}").json()["status"] == "DRAFT"


def test_allow_orphan_detaches_an_excluded_photo_without_disturbing_the_rest(
    client, inbox: Path
) -> None:
    seed = seed_duplicate(client, inbox, extra_shots=1)
    excluded = client.post(f"/api/v1/products/{seed.product_id}/photos/{seed.photo_id}/exclude")
    assert excluded.status_code == 200, excluded.text
    before = client.get(f"/api/v1/products/{seed.product_id}").json()
    active_before = [
        (photo["id"], photo["sort_index"], photo["is_primary"]) for photo in before["photos"]
    ]
    label_ids = [photo["id"] for photo in before["excluded_photos"] if photo["is_qr_boundary"]]
    assert len(active_before) == 1
    assert len(before["excluded_photos"]) == 2  # the label shot and the excluded photo

    (line,) = run_files(client, seed.duplicate_run_id)
    assert line["matched_photo_status"] == "EXCLUDED"
    assert line["matched_label"] == f"{seed.sku_code} · EXCLUDED · DRAFT"
    # An excluded photo holds no listing slot, so the dialog must not promise one.
    assert line["matched_slot"] is None
    assert line["can_allow_orphan"] is True
    assert line["reason"] is None

    response = allow_orphan(client, seed.duplicate_run_id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["previous_photo_status"] == "EXCLUDED"
    assert body["photo"]["status"] == "ORPHAN"
    assert body["photo"]["product_id"] is None
    assert body["photo"]["stored_path"].startswith("_unassigned/")
    assert body["product_photo_count"] == 1
    assert body["product_unapproved"] is False
    assert body["orphan_count"] == 1

    after = client.get(f"/api/v1/products/{seed.product_id}").json()
    assert [
        (photo["id"], photo["sort_index"], photo["is_primary"]) for photo in after["photos"]
    ] == active_before
    assert [photo["id"] for photo in after["excluded_photos"]] == label_ids
    assert after["status"] == "DRAFT"
    assert client.get("/api/v1/ingest/orphans").json()["total"] == 1


def test_a_run_written_without_match_keys_still_resolves(client, inbox: Path) -> None:
    """Runs like #58/#59 predate the match keys; the filename they stored must suffice."""
    seed = seed_duplicate(client, inbox, replay_name="IMG_0002.jpg")
    with get_session_factory()() as session:
        run = session.get(IngestionRun, seed.duplicate_run_id)
        assert run is not None and run.details is not None
        legacy = dict(run.details["items"][0])
        for key in (
            "sha256",
            "matched_photo_id",
            "matched_product_id",
            "matched_sku_code",
            "matched_photo_status",
            "matched_product_status",
            "matched_file_present",
        ):
            legacy.pop(key, None)
        assert legacy["action"] == "duplicate"
        run.details = {"items": [legacy]}
        session.commit()

    stored = next(photo for photo in photo_rows() if photo.id == seed.photo_id)
    (line,) = run_files(client, seed.duplicate_run_id)
    # The trail has no SHA-256 to show, so the response reports the matched row's.
    assert line["sha256"] == stored.sha256
    assert line["matched_photo_id"] == seed.photo_id
    assert line["matched_label"] == f"{seed.sku_code} · INGESTED · DRAFT"
    assert line["matched_slot"] == "photo 1 of 1"
    assert line["can_allow_orphan"] is True

    response = allow_orphan(client, seed.duplicate_run_id)

    assert response.status_code == 200, response.text
    assert response.json()["photo"]["id"] == seed.photo_id
    assert response.json()["photo"]["status"] == "ORPHAN"
    assert response.json()["orphan_count"] == 1

