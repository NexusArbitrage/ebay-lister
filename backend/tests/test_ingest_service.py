"""Label-first photo ingestion (Step 3 / module 2).

The rules under test come straight from PLAN §3.4: a photo of the SKU label opens a
product, every shot after it joins that product in capture order, shots that arrive
before any label are parked as orphans, and a QR that does not resolve to a live SKU
never leaks photos into a product.

Every fixture photo is a real JPEG with a real QR symbol and real EXIF, so the decode
and timestamp paths are exercised for real rather than mocked.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import pytest
from app.core.config import get_settings
from app.core.exceptions import ConflictError, ValidationAppError
from app.core.paths import get_data_paths
from app.db.base import get_session_factory
from app.db.enums import IngestionStatus, PhotoStatus, ProductStatus, SkuStatus
from app.models.ingestion import IngestionRun
from app.models.photo import Photo
from app.models.product import Product
from app.models.sku import Sku
from app.services import ingest_service, sku_service
from app.workers.watcher import InboxWatcher
from sqlalchemy import func, select

from photo_factory import write_photo


# --------------------------------------------------------------------------- #
# Fixtures / helpers
# --------------------------------------------------------------------------- #
@pytest.fixture
def sku_codes(db_session) -> list[str]:
    """Two freshly issued codes, still ``GENERATED`` (no product yet)."""
    batch = sku_service.create_batch(db_session, count=2)
    db_session.commit()
    return [sku.code for sku in sorted(batch.skus, key=lambda row: row.sequence_number)]


def _scan(db_session, *, dry_run: bool = False):
    """Scan the way production does: the caller owns the commit, then the inbox is drained."""
    result = ingest_service.scan_inbox(dry_run=dry_run, db=db_session)
    if not dry_run:
        db_session.commit()
        ingest_service.remove_consumed_inbox_files(result.consumed_sources, paths=get_data_paths())
    return result


def _photos(db_session) -> list[Photo]:
    return list(db_session.scalars(select(Photo).order_by(Photo.sort_index, Photo.id)))


def _wait_for(predicate: Callable[[], bool], timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


# --------------------------------------------------------------------------- #
# Labelling / filtering
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("name", "ignored"),
    [
        ("IMG_0001.jpg", False),
        ("photo.jpeg", False),
        ("shot.PNG", False),
        (".hidden.jpg", True),
        ("~$draft.jpg", True),
        ("photo.jpg.tmp", True),
        ("photo.jpg.syncthing.tmp", True),
        (".syncthing.photo.jpg.tmp", True),
        ("notes.txt", True),
        ("archive.zip", True),
    ],
)
def test_is_ignorable_file(tmp_path: Path, name: str, ignored: bool) -> None:
    path = tmp_path / name
    path.write_bytes(b"x")

    extensions = get_settings().photo_extension_list

    assert ingest_service.is_ignorable_file(path, extensions) is ignored


def test_inbox_listing_skips_noise(inbox: Path) -> None:
    write_photo(inbox / "IMG_0001.jpg")
    (inbox / ".DS_Store").write_bytes(b"junk")
    (inbox / "IMG_0002.jpg.tmp").write_bytes(b"partial")

    assert ingest_service.inbox_file_count() == 1
    assert [path.name for path in ingest_service.inbox_files()] == ["IMG_0001.jpg"]


# --------------------------------------------------------------------------- #
# Label-first slicing
# --------------------------------------------------------------------------- #
def test_label_shot_opens_a_product_and_later_shots_join_it(db_session, sku_codes, inbox) -> None:
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:05", tint=-8)
    write_photo(inbox / "IMG_0003.jpg", captured_at="2026:08:12 10:00:09", tint=8)

    result = _scan(db_session)

    assert result.status is IngestionStatus.COMPLETED
    assert result.run_id is not None
    assert result.dry_run is False
    assert (result.counts.files_seen, result.counts.files_processed) == (3, 3)
    assert (result.counts.photos_linked, result.counts.photos_orphaned) == (2, 0)
    assert result.counts.products_created == 1
    assert result.counts.error_count == 0

    product = db_session.scalar(select(Product))
    assert product is not None
    assert product.sku_code == first
    assert product.status is ProductStatus.DRAFT

    sku = db_session.scalar(select(Sku).where(Sku.code == first))
    assert sku.status is SkuStatus.ASSIGNED
    assert sku.assigned_at is not None

    boundary, primary, second = _photos(db_session)
    assert boundary.is_qr_boundary is True
    assert boundary.status is PhotoStatus.EXCLUDED
    assert boundary.sort_index == 0
    assert boundary.qr_code == first
    assert primary.is_primary is True
    assert primary.status is PhotoStatus.INGESTED
    assert second.is_primary is False
    assert second.sort_index == 2
    assert [photo.stored_path for photo in _photos(db_session)] == [
        f"{first}/01.jpg",
        f"{first}/02.jpg",
        f"{first}/03.jpg",
    ]

    paths = get_data_paths()
    for photo in _photos(db_session):
        assert (paths.processed / photo.stored_path).is_file()
        assert photo.thumbnail_path is not None
        assert (paths.derived / photo.thumbnail_path).is_file()
        assert (paths.derived / f"ai/{photo.id}.jpg").is_file()
        assert photo.sha256
        assert photo.width == 900 and photo.height == 700
    assert list(inbox.iterdir()) == []


def test_each_label_starts_its_own_product(db_session, sku_codes, inbox) -> None:
    """Two labels in one batch: photos are sliced by which label came last."""
    first, second = sku_codes
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-10)
    write_photo(inbox / "IMG_0003.jpg", qr_code=second, captured_at="2026:08:12 10:00:08")
    write_photo(inbox / "IMG_0004.jpg", captured_at="2026:08:12 10:00:12", tint=10)
    write_photo(inbox / "IMG_0005.jpg", captured_at="2026:08:12 10:00:16", tint=20)

    result = _scan(db_session)

    assert result.counts.products_created == 2
    assert result.counts.photos_linked == 3
    assert result.counts.photos_orphaned == 0

    products = {product.sku_code: product for product in db_session.scalars(select(Product)).all()}
    assert set(products) == {first, second}

    counts = {
        code: db_session.scalar(select(func.count(Photo.id)).where(Photo.product_id == product.id))
        for code, product in products.items()
    }
    assert counts == {first: 2, second: 3}

    # Each product keeps its own zero-based ordering and its own single primary.
    for product in products.values():
        photos = list(
            db_session.scalars(
                select(Photo).where(Photo.product_id == product.id).order_by(Photo.sort_index)
            )
        )
        assert [photo.sort_index for photo in photos] == list(range(len(photos)))
        assert sum(1 for photo in photos if photo.is_primary) == 1
        assert [photo.stored_path for photo in photos] == [
            f"{product.sku_code}/{index:02d}.jpg" for index in range(1, len(photos) + 1)
        ]


def test_shots_before_any_label_are_parked_as_orphans(db_session, inbox) -> None:
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 09:00:04", tint=-12)

    result = _scan(db_session)

    assert result.counts.photos_orphaned == 2
    assert result.counts.photos_linked == 0
    assert result.counts.products_created == 0
    assert db_session.scalar(select(func.count(Product.id))) == 0
    assert ingest_service.orphan_count(db_session) == 2

    paths = get_data_paths()
    for photo in _photos(db_session):
        assert photo.status is PhotoStatus.ORPHAN
        assert photo.product_id is None
        assert photo.stored_path.startswith("_unassigned/")
        assert (paths.processed / photo.stored_path).is_file()
    assert ingest_service.latest_run(db_session).photos_orphaned == 2


def test_unknown_qr_code_is_parked_not_linked(db_session, inbox) -> None:
    """A label that matches no SKU must not silently start a product."""
    write_photo(inbox / "IMG_0001.jpg", qr_code="NOPE-9999", captured_at="2026:08:12 10:00:00")

    result = _scan(db_session)

    assert result.counts.photos_orphaned == 1
    assert result.counts.products_created == 0
    photo = _photos(db_session)[0]
    assert photo.status is PhotoStatus.ORPHAN
    assert photo.qr_code == "NOPE-9999"
    assert photo.is_qr_boundary is False
    assert "does not match any SKU" in result.details[0]["message"]


def test_void_sku_label_is_parked_and_closes_the_slice(db_session, sku_codes, inbox) -> None:
    """A voided label ends the previous product's slice; its photos become orphans."""
    first, second = sku_codes
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-10)

    _scan(db_session)
    product_id = db_session.scalar(select(Product.id))
    assert (
        db_session.scalar(select(func.count(Photo.id)).where(Photo.product_id == product_id)) == 2
    )

    # A label that was printed and then voided must never open a product.
    sku_service.void_sku(db_session, second)
    db_session.commit()
    write_photo(inbox / "IMG_0003.jpg", qr_code=second, captured_at="2026:08:12 11:00:00")
    write_photo(inbox / "IMG_0004.jpg", captured_at="2026:08:12 11:00:04", tint=-20)

    result = _scan(db_session)

    assert result.counts.photos_orphaned == 2
    assert result.counts.photos_linked == 0
    assert "VOID" in result.details[0]["message"]
    assert db_session.scalar(select(func.count(Product.id))) == 1
    assert (
        db_session.scalar(select(func.count(Photo.id)).where(Photo.product_id == product_id)) == 2
    )


def test_rescanning_the_same_bytes_creates_no_duplicates(db_session, sku_codes, inbox) -> None:
    """Syncthing replays are common, so SHA-256 dedup has to hold across runs."""
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)
    replay = {path.name: path.read_bytes() for path in inbox.iterdir()}

    _scan(db_session)
    assert db_session.scalar(select(func.count(Photo.id))) == 2

    for name, payload in replay.items():
        (inbox / name).write_bytes(payload)

    second = _scan(db_session)

    assert second.counts.duplicates_skipped == 2
    assert second.counts.files_processed == 0
    assert second.counts.photos_linked == 0
    assert db_session.scalar(select(func.count(Photo.id))) == 2
    assert db_session.scalar(select(func.count(Product.id))) == 1
    assert ingest_service.latest_run(db_session).duplicates_skipped == 2


# --------------------------------------------------------------------------- #
# Inbox consumption (post-commit)
# --------------------------------------------------------------------------- #
def test_the_inbox_original_leaves_only_after_the_commit(db_session, sku_codes, inbox) -> None:
    """The archive copy is written inside the transaction; the original survives a rollback."""
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    source = inbox / "IMG_0001.jpg"
    paths = get_data_paths()

    result = ingest_service.scan_inbox(db=db_session)

    # Archived and flushed, yet nothing is consumed while the transaction is still open.
    (photo,) = _photos(db_session)
    assert (paths.processed / photo.stored_path).is_file()
    assert source.is_file()
    assert result.consumed_sources == [source]
    assert result.details[0]["inbox_removed"] is True

    db_session.commit()
    assert ingest_service.remove_consumed_inbox_files(result.consumed_sources, paths=paths) == 0

    assert not source.exists()
    assert ingest_service.inbox_file_count() == 0


def test_a_rolled_back_scan_keeps_the_inbox_original(db_session, sku_codes, inbox) -> None:
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    source = inbox / "IMG_0001.jpg"

    ingest_service.scan_inbox(db=db_session)
    db_session.rollback()  # the transaction never reached the caller's commit

    assert source.is_file()
    assert db_session.scalar(select(func.count(Photo.id))) == 0


def test_a_verified_duplicate_is_removed_from_the_inbox(db_session, sku_codes, inbox) -> None:
    """A replayed photo is spare once its archive copy is confirmed on disk (Syncthing case)."""
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)
    replay = {path.name: path.read_bytes() for path in inbox.iterdir()}

    _scan(db_session)
    for name, payload in replay.items():
        (inbox / name).write_bytes(payload)

    second = _scan(db_session)

    assert second.counts.duplicates_skipped == 2
    assert [detail["inbox_removed"] for detail in second.details] == [True, True]
    assert second.consumed_sources == [inbox / "IMG_0001.jpg", inbox / "IMG_0002.jpg"]
    assert list(inbox.iterdir()) == []
    assert db_session.scalar(select(func.count(Photo.id))) == 2


def test_a_duplicate_without_its_archive_copy_stays_in_the_inbox(
    db_session, sku_codes, inbox
) -> None:
    """Never destroy the last copy of a photo: no archive file, no unlink."""
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    replay = (inbox / "IMG_0001.jpg").read_bytes()
    _scan(db_session)

    (photo,) = _photos(db_session)
    (get_data_paths().processed / photo.stored_path).unlink()
    (inbox / "IMG_0001.jpg").write_bytes(replay)

    second = _scan(db_session)

    assert second.counts.duplicates_skipped == 1
    assert second.details[0]["inbox_removed"] is False
    assert second.consumed_sources == []
    assert (inbox / "IMG_0001.jpg").is_file()


def test_consumed_inbox_files_are_kept_when_the_kill_switch_is_off(
    db_session, sku_codes, inbox
) -> None:
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    settings = get_settings().model_copy(update={"ingest_remove_consumed_inbox_files": False})

    result = ingest_service.scan_inbox(db=db_session, settings=settings)

    assert result.counts.files_processed == 1
    assert result.consumed_sources == []
    assert result.details[0]["inbox_removed"] is False
    assert (inbox / "IMG_0001.jpg").is_file()


def test_remove_consumed_inbox_files_refuses_paths_outside_the_inbox(inbox, tmp_path) -> None:
    outside = tmp_path / "keep.jpg"
    outside.write_bytes(b"not ours")
    inside = inbox / "IMG_0001.jpg"
    write_photo(inside)

    failed = ingest_service.remove_consumed_inbox_files([outside, inside], paths=get_data_paths())

    assert failed == 1
    assert outside.is_file()
    assert not inside.exists()


def test_dry_run_plans_without_writing(db_session, sku_codes, inbox) -> None:
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)

    result = _scan(db_session, dry_run=True)

    assert result.dry_run is True
    assert result.run_id is None
    assert (result.counts.files_processed, result.counts.photos_linked) == (2, 1)
    assert result.counts.products_created == 1
    # Nothing was persisted and the inbox is untouched, so a real scan still works.
    assert db_session.scalar(select(func.count(Photo.id))) == 0
    assert db_session.scalar(select(func.count(Product.id))) == 0
    assert ingest_service.list_runs(db_session)[1] == 0
    assert ingest_service.inbox_file_count() == 2
    assert result.consumed_sources == []

    assert _scan(db_session).counts.photos_linked == 1
    assert ingest_service.inbox_file_count() == 0


def test_a_second_scan_is_refused_while_one_is_running(db_session) -> None:
    """Single-flight: a watcher burst collapses into one scan instead of a backlog."""
    assert ingest_service.scan_is_running() is False

    with ingest_service._SCAN_LOCK:  # the lock *is* the contract, so hold it directly
        assert ingest_service.scan_is_running() is True
        with pytest.raises(ingest_service.ScanInProgressError) as excinfo:
            ingest_service.scan_inbox(db=db_session)
        assert excinfo.value.code == "INGEST_SCAN_IN_PROGRESS"
        assert isinstance(excinfo.value, ConflictError)

    assert ingest_service.scan_is_running() is False


# --------------------------------------------------------------------------- #
# Orphan reassignment
# --------------------------------------------------------------------------- #
def test_orphan_can_be_attached_to_a_generated_sku(db_session, sku_codes, inbox) -> None:
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    _scan(db_session)

    photo = _photos(db_session)[0]
    assert photo.status is PhotoStatus.ORPHAN
    assert photo.stored_path.startswith("_unassigned/")

    result = ingest_service.assign_orphan_photo(db_session, photo.id, sku_code=first)

    assert result.product_created is True
    assert result.sku_code == first
    assert result.is_primary is True
    assert result.product.status is ProductStatus.DRAFT

    paths = get_data_paths()
    assert photo.stored_path == f"{first}/01.jpg"
    assert photo.status is PhotoStatus.INGESTED
    assert photo.is_primary is True
    assert photo.sort_index == 0
    assert photo.product_id == result.product.id
    assert (paths.processed / photo.stored_path).is_file()
    assert not (paths.processed / "_unassigned").exists()
    assert ingest_service.orphan_count(db_session) == 0


def test_reassigning_appends_to_an_existing_product(db_session, sku_codes, inbox) -> None:
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)
    _scan(db_session)

    write_photo(inbox / "IMG_0003.jpg", captured_at="2026:08:12 08:00:00", tint=25)
    _scan(db_session)
    orphan = db_session.scalar(select(Photo).where(Photo.status == PhotoStatus.ORPHAN))
    assert orphan is not None

    result = ingest_service.assign_orphan_photo(db_session, orphan.id, sku_code=first)

    assert result.product_created is False
    assert result.is_primary is False
    assert orphan.sort_index == 2
    assert orphan.stored_path == f"{first}/03.jpg"


def test_reassigning_an_attached_photo_is_rejected(db_session, sku_codes, inbox) -> None:
    first = sku_codes[0]
    write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
    _scan(db_session)
    attached = db_session.scalar(select(Photo).where(Photo.product_id.is_not(None)))

    with pytest.raises(ConflictError) as excinfo:
        ingest_service.assign_orphan_photo(db_session, attached.id, sku_code=first)
    assert excinfo.value.code == "PHOTO_ALREADY_ASSIGNED"


def test_assignment_requires_a_target(db_session, inbox) -> None:
    write_photo(inbox / "IMG_0001.jpg", captured_at="2026:08:12 09:00:00")
    _scan(db_session)
    photo = _photos(db_session)[0]

    with pytest.raises(ValidationAppError) as excinfo:
        ingest_service.assign_orphan_photo(db_session, photo.id)
    assert excinfo.value.code == "ASSIGNMENT_TARGET_REQUIRED"


# --------------------------------------------------------------------------- #
# Watcher integration (real OS observer, real files)
# --------------------------------------------------------------------------- #
def test_watcher_ingests_photos_dropped_into_the_inbox(sku_codes, inbox) -> None:
    """Event → debounce → scan, end to end, the way Syncthing delivers a batch."""
    first = sku_codes[0]
    settings = get_settings().model_copy(update={"watcher_debounce_seconds": 0.1})
    watcher = InboxWatcher(paths=get_data_paths(), settings=settings)

    assert watcher.start() is True
    try:
        write_photo(inbox / "IMG_0001.jpg", qr_code=first, captured_at="2026:08:12 10:00:00")
        write_photo(inbox / "IMG_0002.jpg", captured_at="2026:08:12 10:00:04", tint=-8)

        def ingested() -> bool:
            with get_session_factory()() as session:
                return session.scalar(select(func.count(Photo.id))) == 2

        assert _wait_for(ingested), "the watcher never ingested the dropped photos"
        assert watcher.wait_until_idle(timeout=15) is True
    finally:
        watcher.stop()

    status = watcher.status()
    assert status.running is False
    assert status.debounce_seconds == 0.1
    assert status.scans_completed >= 1
    assert status.last_scan_at is not None
    assert status.last_error is None

    with get_session_factory()() as session:
        photos = list(session.scalars(select(Photo).order_by(Photo.sort_index)))
        assert [photo.status for photo in photos] == [PhotoStatus.EXCLUDED, PhotoStatus.INGESTED]
        run = ingest_service.latest_run(session)
        assert run.trigger.value == "WATCH"
        assert run.photos_linked == 1

    # The watcher owns the session, so it also owns the post-commit drain.
    assert list(inbox.iterdir()) == []


def test_watcher_ignores_partial_syncthing_files(inbox) -> None:
    """A ``.syncthing.NAME.tmp`` file must not trigger a scan on its own."""
    settings = get_settings().model_copy(update={"watcher_debounce_seconds": 0.1})
    watcher = InboxWatcher(paths=get_data_paths(), settings=settings)

    assert watcher.start() is True
    try:
        (inbox / ".syncthing.IMG_0009.jpg.tmp").write_bytes(b"half a photo")
        time.sleep(1.0)  # longer than the debounce: a scan would have fired by now
        assert watcher.wait_until_idle(timeout=5) is True
    finally:
        watcher.stop()

    status = watcher.status()
    assert status.scans_completed == 0
    assert status.pending_events == 0

    with get_session_factory()() as session:
        assert session.scalar(select(func.count(IngestionRun.id))) == 0
