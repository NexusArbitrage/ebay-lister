"""Label-first ingestion: scan ``data/inbox``, slice by QR boundary, persist photos.

The workflow this implements (plan D18 / §3.3):

1. Photos land in ``data/inbox`` (Syncthing from the phone).
2. Files are ordered by capture time, deduplicated by SHA-256 and decoded for QR codes.
3. A photo whose QR matches a known ``Sku.code`` becomes a **boundary**: the SKU is
   flipped to ``ASSIGNED``, a ``Product`` is created, and the label shot itself is
   archived with ``status=EXCLUDED`` (kept on disk, never published).
4. Every following photo attaches to that product with an incrementing ``sort_index``
   until the next label appears. Photos seen before any valid label are ``ORPHAN``s in
   ``processed/_unassigned`` and can be rescued later with
   :func:`assign_orphan_photo`.
5. Only once the scan has **committed** is the inbox original unlinked
   (:func:`remove_consumed_inbox_files`), so a rolled-back scan leaves every original in
   place. No bytes are ever served from the inbox again — media comes from
   ``data/processed`` — so draining it cannot break the orphan tray or a later assignment.

The scan itself is guarded by a single-flight lock: the inbox watcher, the API and a
manual click can all fire at once, and only one of them may touch the inbox.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationAppError
from app.core.logging import get_logger
from app.core.paths import DataPaths, get_data_paths
from app.db.base import session_scope, utcnow
from app.db.enums import (
    CapturedAtSource,
    IngestionStatus,
    IngestionTrigger,
    PhotoStatus,
    ProductStatus,
    SkuStatus,
)
from app.models.ingestion import IngestionRun
from app.models.photo import Photo
from app.models.product import Product
from app.models.sku import Sku
from app.services import image_service, listing_service
from app.services.image_service import ImageValidationError
from app.services.qr_service import decode_qr_from_file

logger = get_logger("ingest")

#: Cap on per-file audit entries stored in ``IngestionRun.details`` (payload size).
DETAIL_LIMIT = 500

#: Files that are still being written / are not real photos.
IGNORED_SUFFIXES = (".tmp", ".part", ".crdownload", ".filepart", ".swp", ".lock")
IGNORED_PREFIXES = (".", "~$")
IGNORED_FRAGMENTS = (".syncthing", ".!sync", "~syncthing~")

#: Only one scan may run per process (thread-based single-flight).
_SCAN_LOCK = threading.Lock()

#: Product states whose photos belong to something eBay or Vinted may already hold. Derived from
#: ``listing_service.LOCKED_PHOTO_STATUSES`` minus ``ARCHIVED``: a retired product may still hand
#: a photo to the orphan tray, but only after an explicit confirmation.
LIVE_PRODUCT_STATUSES: Final = tuple(
    status
    for status in listing_service.LOCKED_PHOTO_STATUSES
    if status is not ProductStatus.ARCHIVED
)


class ScanInProgressError(ConflictError):
    """Raised when a scan is requested while another one is already running."""

    code = "INGEST_SCAN_IN_PROGRESS"
    message = "An ingestion scan is already running."


@dataclass(slots=True)
class Candidate:
    """A file in the inbox that survived filtering, with its cheap metadata."""

    path: Path
    filename: str
    captured_at: datetime
    captured_at_source: CapturedAtSource
    sha256: str = ""
    qr_codes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ProductSlot:
    """The product currently receiving photos (one per SKU inside a single scan)."""

    sku: Sku
    product: Product | None
    next_sort_index: int
    next_file_index: int
    has_primary: bool


@dataclass(slots=True)
class PlannedPhoto:
    """A photo the scanner intends to create; built before anything is written."""

    candidate: Candidate
    slot: ProductSlot | None
    sort_index: int
    file_index: int
    is_primary: bool
    is_qr_boundary: bool
    status: PhotoStatus
    qr_code: str | None = None


@dataclass(slots=True)
class ScanCounts:
    """The counters persisted on ``IngestionRun`` (and returned to the UI)."""

    files_seen: int = 0
    files_processed: int = 0
    photos_linked: int = 0
    photos_orphaned: int = 0
    products_created: int = 0
    duplicates_skipped: int = 0
    error_count: int = 0
    last_error: str | None = None


@dataclass(slots=True)
class ScanResult:
    """Outcome of one :func:`scan_inbox` call."""

    trigger: IngestionTrigger
    dry_run: bool
    run_id: int | None
    status: IngestionStatus
    counts: ScanCounts
    details: list[dict[str, Any]]
    started_at: datetime
    finished_at: datetime
    #: Inbox files whose bytes are archived on disk *and* recorded in the database. Unlink
    #: them with :func:`remove_consumed_inbox_files` only after the transaction commits, so a
    #: rollback leaves every original in the inbox. Always empty for a dry run.
    consumed_sources: list[Path] = field(default_factory=list)


@dataclass(slots=True)
class AssignmentResult:
    """Outcome of :func:`assign_orphan_photo`."""

    photo: Photo
    product: Product
    sku_code: str
    is_primary: bool
    product_created: bool


@dataclass(frozen=True, slots=True)
class DeletedPhotoFile:
    """The disk locations of a deleted photo, snapshotted before the row goes away."""

    photo_id: int
    stored_path: str


@dataclass(slots=True)
class OrphanDeletion:
    """Outcome of a delete: the files to tidy up once the commit succeeded, plus the backlog."""

    files: list[DeletedPhotoFile]
    remaining_count: int


@dataclass(frozen=True, slots=True)
class DuplicateMatch:
    """The live resolution of one ``duplicate`` audit entry.

    A duplicate line names the inbox file, never the row it collided with (runs written before
    :func:`_matched_fields` existed carry nothing but the filename), so the match is computed
    when it is needed: for the ``GET .../files`` listing the page renders and for the
    ``allow-orphan`` action behind the button.
    """

    file_index: int
    file: str
    message: str | None = None
    #: ``None`` when the matched row is gone or ambiguous — see ``blocker``.
    photo: Photo | None = None
    product: Product | None = None
    sku_code: str | None = None
    #: Hard stop code (``PHOTO_ON_LIVE_PRODUCT``, …) or ``None`` when a move is allowed.
    blocker: str | None = None
    blocker_message: str | None = None
    blocker_details: dict[str, Any] = field(default_factory=dict)
    #: The photo already sits in the tray: the action is a successful no-op.
    already_orphaned: bool = False
    #: The matched product is ``ARCHIVED``: the move needs ``confirm_archived``.
    requires_archive_confirmation: bool = False
    #: ``archive`` | ``inbox`` | ``missing`` — where a move would take the bytes from.
    source: str | None = None
    #: The inbox original whose SHA-256 still matches ``photos.sha256`` (``source == "inbox"``).
    inbox_path: Path | None = None

    @property
    def can_allow_orphan(self) -> bool:
        """True when the button may act (an ``ARCHIVED`` match still asks to confirm)."""
        return self.blocker is None and not self.already_orphaned

    @property
    def reason(self) -> str | None:
        """One line for the UI: why the photo cannot move, or what the click will do."""
        if self.blocker_message:
            return self.blocker_message
        if self.already_orphaned:
            return "Already in the Orphan Tray."
        if self.requires_archive_confirmation and self.sku_code:
            return f"{self.sku_code} is ARCHIVED — confirm to detach the photo from it."
        return None


@dataclass(frozen=True, slots=True)
class RunFileResolution:
    """One audit entry of a run plus its duplicate match, ready for the API to serialise."""

    index: int
    entry: dict[str, Any]
    match: DuplicateMatch | None = None
    #: ``SKU-0075 · EXCLUDED · DRAFT`` — what the duplicate collides with, at a glance.
    label: str | None = None
    #: ``photo 3 of 4`` while it is still one of the product's listing photos, else ``None``.
    slot: str | None = None


@dataclass(slots=True)
class AllowOrphanResult:
    """Outcome of :func:`allow_duplicate_to_orphans`."""

    run_id: int
    file_index: int
    file: str
    photo: Photo
    #: The photo's status before the move (``INGESTED``, ``EXCLUDED``, ``ORPHAN``, …).
    previous_photo_status: str
    previous_product_id: int | None
    previous_sku_code: str | None
    previous_product_status: str | None
    #: False only for the already-orphaned no-op and for a photo that had no product.
    detached: bool
    already_orphaned: bool
    #: ``archive`` | ``inbox`` — where the bytes that now live in ``_unassigned`` came from.
    sourced_from: str
    #: Active photos left on the product (0 when there was none).
    product_photo_count: int
    product_unapproved: bool
    orphan_count: int


# --------------------------------------------------------------------------- #
# Inbox discovery
# --------------------------------------------------------------------------- #
def is_ignorable_file(path: Path, extensions: Sequence[str]) -> bool:
    """True for hidden, Syncthing-temporary or unsupported files."""
    name = path.name
    lowered = name.lower()
    if not path.is_file():
        return True
    if lowered.startswith(IGNORED_PREFIXES):
        return True
    if any(fragment in lowered for fragment in IGNORED_FRAGMENTS):
        return True
    if lowered.endswith(tuple(IGNORED_SUFFIXES)):
        return True
    return path.suffix.lower() not in extensions


def inbox_files(paths: DataPaths | None = None, settings: Settings | None = None) -> list[Path]:
    """Supported, fully-visible files sitting in the inbox right now."""
    paths = paths or get_data_paths()
    settings = settings or get_settings()
    if not paths.inbox.is_dir():
        return []
    extensions = settings.photo_extension_list
    return sorted(
        (entry for entry in paths.inbox.iterdir() if not is_ignorable_file(entry, extensions)),
        key=lambda entry: entry.name.lower(),
    )


def inbox_file_count(paths: DataPaths | None = None, settings: Settings | None = None) -> int:
    """How many photos are queued in the inbox (used by ``GET /ingest/status``)."""
    return len(inbox_files(paths, settings))


def _scan_candidates(paths: DataPaths, settings: Settings) -> list[Candidate]:
    """Filter, timestamp and order the inbox contents.

    Ordering is ``(captured_at, filename)`` — phone clocks are stable enough for this,
    and the filename tiebreak keeps two scans over the same folder deterministic.
    """
    extensions = settings.photo_extension_list
    if not paths.inbox.is_dir():
        return []

    candidates: list[Candidate] = []
    for entry in paths.inbox.iterdir():
        if is_ignorable_file(entry, extensions):
            continue
        try:
            captured_at, source = image_service.extract_captured_at(entry, settings=settings)
        except (OSError, ValueError) as exc:
            logger.warning("Skipping unreadable inbox file %s: %s", entry.name, exc)
            continue
        candidates.append(
            Candidate(
                path=entry,
                filename=entry.name,
                captured_at=captured_at,
                captured_at_source=source,
            )
        )

    candidates.sort(key=lambda candidate: (candidate.captured_at, candidate.filename.lower()))
    return candidates


def _matched_fields(photo: Photo, paths: DataPaths | None) -> dict[str, Any]:
    """What a ``duplicate`` entry collided with, so the trail explains itself later.

    A duplicate line used to say only "SHA-256 already ingested", which left nobody able to
    tell *which* photo it matched without re-hashing the inbox file. Recording the row, its
    product and the statuses makes the entry self-describing. Extra JSON keys are backwards
    compatible (``IngestionDetailItem`` allows extras) and runs written before this simply lack
    them — :func:`list_run_files` resolves those live instead.
    """
    product = photo.product if photo.product_id is not None else None
    fields: dict[str, Any] = {
        "sha256": photo.sha256,
        "matched_photo_id": photo.id,
        "matched_product_id": photo.product_id,
        "matched_sku_code": product.sku_code if product is not None else None,
        "matched_photo_status": photo.status.value,
        "matched_product_status": product.status.value if product is not None else None,
    }
    if paths is not None:
        fields["matched_file_present"] = _archive_copy_exists(paths, photo)
    return fields


def _add_detail(
    details: list[dict[str, Any]],
    candidate: Candidate,
    action: str,
    *,
    message: str | None = None,
    photo: Photo | None = None,
    inbox_removed: bool | None = None,
    matched_photo: Photo | None = None,
    paths: DataPaths | None = None,
) -> None:
    """Append one audit entry, capped at :data:`DETAIL_LIMIT`.

    ``photo`` describes what was *created* (ingested/orphan); ``matched_photo`` describes what a
    *duplicate* collided with.
    """
    if len(details) >= DETAIL_LIMIT:
        return
    entry: dict[str, Any] = {
        "file": candidate.filename,
        "action": action,
        "captured_at": candidate.captured_at.isoformat(),
        "captured_at_source": candidate.captured_at_source.value,
    }
    if candidate.qr_codes:
        entry["qr_code"] = candidate.qr_codes[0]
    if message:
        entry["message"] = message
    if inbox_removed is not None:
        entry["inbox_removed"] = inbox_removed
    if photo is not None:
        entry.update(
            {
                "photo_id": photo.id,
                "product_id": photo.product_id,
                "sort_index": photo.sort_index,
                "status": photo.status.value,
                "is_primary": photo.is_primary,
            }
        )
    if matched_photo is not None:
        entry.update(_matched_fields(matched_photo, paths))
    details.append(entry)


def _match_sku(db: Session, qr_codes: Sequence[str]) -> tuple[Sku | None, str | None]:
    """Resolve the label shown in a boundary photo.

    The first decoded code is authoritative: a photo showing two labels at once is
    ambiguous, so honouring a later code would silently mix two products together.
    Returns ``(sku, warning)``; a warning means "park this photo as an orphan".
    """
    if not qr_codes:
        return None, None
    code = qr_codes[0]
    sku = db.scalar(select(Sku).where(Sku.code == code))
    if sku is None:
        return None, f"QR code {code!r} does not match any SKU code"
    if sku.status == SkuStatus.VOID:
        return None, f"QR code {code!r} belongs to a VOID SKU"
    return sku, None


def _has_primary(db: Session, product: Product) -> bool:
    stmt = (
        select(Photo.id).where(Photo.product_id == product.id, Photo.is_primary.is_(True)).limit(1)
    )
    return db.scalar(stmt) is not None


def _next_file_index(db: Session, product: Product) -> int:
    """First ``{sku}/{NN}.jpg`` slot that is not already taken."""
    used = set(db.scalars(select(Photo.stored_path).where(Photo.product_id == product.id)))
    index = 1
    while f"{product.sku_code}/{image_service.stored_filename(index)}" in used:
        index += 1
    return index


def _open_slot(db: Session, sku: Sku) -> ProductSlot:
    """Continue an existing product, or start a fresh one for a ``GENERATED`` SKU."""
    product = sku.product
    if product is None:
        return ProductSlot(
            sku=sku,
            product=None,
            next_sort_index=0,
            next_file_index=1,
            has_primary=False,
        )
    highest = db.scalar(select(func.max(Photo.sort_index)).where(Photo.product_id == product.id))
    return ProductSlot(
        sku=sku,
        product=product,
        next_sort_index=(highest if highest is not None else -1) + 1,
        next_file_index=_next_file_index(db, product),
        has_primary=_has_primary(db, product),
    )


def _archive_copy_exists(paths: DataPaths, photo: Photo) -> bool:
    """True when the photo's archived bytes are on disk (the precondition for unlinking)."""
    return image_service.processed_file(paths, photo.stored_path).is_file()


def _is_redundant_duplicate(paths: DataPaths, existing: Photo, settings: Settings) -> bool:
    """True when an inbox file repeats a row whose archive copy is still on disk.

    The SHA-256 match proves the inbox file *is* that photo; the archive check proves we still
    hold those bytes. Only when both hold may the inbox copy go — a row without its file must
    never cost us the last copy of a photo.
    """
    if not settings.ingest_remove_consumed_inbox_files:
        return False
    return _archive_copy_exists(paths, existing)


def _plan(
    db: Session,
    candidates: Sequence[Candidate],
    details: list[dict[str, Any]],
    counts: ScanCounts,
    *,
    paths: DataPaths,
    settings: Settings,
) -> tuple[list[PlannedPhoto], list[Path]]:
    """Decide what every file becomes, without writing anything.

    This is a pure read pass, so ``dry_run`` and a real scan share one code path: the
    plan is identical, only :func:`_apply` is skipped. Returns the plan plus the inbox files
    that are provably redundant already — a duplicate whose archive copy is verified on disk —
    which may be unlinked once the transaction commits. In a dry run those paths are what
    :func:`_apply` *would* hand back, so an ``inbox_removed`` audit flag is a prediction.
    """
    plan: list[PlannedPhoto] = []
    redundant: list[Path] = []
    slots: dict[int, ProductSlot] = {}
    active: ProductSlot | None = None

    for candidate in candidates:
        try:
            candidate.sha256 = image_service.compute_sha256(candidate.path)
        except OSError as exc:
            counts.error_count += 1
            counts.last_error = f"{candidate.filename}: {exc}"
            _add_detail(details, candidate, "error", message=f"unreadable: {exc}")
            continue

        existing = db.scalar(select(Photo).where(Photo.sha256 == candidate.sha256))
        if existing is not None:
            counts.duplicates_skipped += 1
            consumable = _is_redundant_duplicate(paths, existing, settings)
            _add_detail(
                details,
                candidate,
                "duplicate",
                message="SHA-256 already ingested",
                inbox_removed=consumable,
                matched_photo=existing,
                paths=paths,
            )
            if consumable:
                redundant.append(candidate.path)
            continue

        try:
            candidate.qr_codes = decode_qr_from_file(candidate.path)
        except Exception as exc:  # noqa: BLE001 - a broken decoder must not abort the scan
            logger.warning("QR decode failed for %s: %s", candidate.filename, exc)
            candidate.qr_codes = []

        sku, warning = _match_sku(db, candidate.qr_codes)
        if warning is not None:
            active = None
            _add_detail(details, candidate, "orphan", message=warning)
            plan.append(
                PlannedPhoto(
                    candidate=candidate,
                    slot=None,
                    sort_index=0,
                    file_index=1,
                    is_primary=False,
                    is_qr_boundary=False,
                    status=PhotoStatus.ORPHAN,
                    qr_code=candidate.qr_codes[0] if candidate.qr_codes else None,
                )
            )
            continue

        if sku is not None:
            slot = slots.get(sku.id)
            if slot is None:
                slot = _open_slot(db, sku)
                slots[sku.id] = slot
            active = slot
            # The label shot is a boundary marker: archived, never published.
            plan.append(
                PlannedPhoto(
                    candidate=candidate,
                    slot=slot,
                    sort_index=slot.next_sort_index,
                    file_index=slot.next_file_index,
                    is_primary=False,
                    is_qr_boundary=True,
                    status=PhotoStatus.EXCLUDED,
                    qr_code=candidate.qr_codes[0],
                )
            )
            slot.next_sort_index += 1
            slot.next_file_index += 1
            continue

        if active is None:
            _add_detail(details, candidate, "orphan", message="no QR label seen yet")
            plan.append(
                PlannedPhoto(
                    candidate=candidate,
                    slot=None,
                    sort_index=0,
                    file_index=1,
                    is_primary=False,
                    is_qr_boundary=False,
                    status=PhotoStatus.ORPHAN,
                )
            )
            continue

        is_primary = not active.has_primary
        plan.append(
            PlannedPhoto(
                candidate=candidate,
                slot=active,
                sort_index=active.next_sort_index,
                file_index=active.next_file_index,
                is_primary=is_primary,
                is_qr_boundary=False,
                status=PhotoStatus.INGESTED,
            )
        )
        active.has_primary = active.has_primary or is_primary
        active.next_sort_index += 1
        active.next_file_index += 1

    return plan, redundant


def _summarise(plan: Sequence[PlannedPhoto], counts: ScanCounts) -> None:
    """Fill the counters from a plan (dry runs never reach :func:`_apply`)."""
    counts.files_processed = len(plan)
    counts.photos_linked = sum(
        1 for planned in plan if planned.slot is not None and planned.status is PhotoStatus.INGESTED
    )
    counts.photos_orphaned = sum(1 for planned in plan if planned.slot is None)
    counts.products_created = len(
        {
            id(planned.slot)
            for planned in plan
            if planned.slot is not None and planned.slot.product is None
        }
    )


def _create_product(sku: Sku) -> Product:
    """Bind a ``GENERATED`` SKU to a fresh ``DRAFT`` product."""
    now = utcnow()
    product = Product(
        sku=sku,
        sku_code=sku.code,
        status=ProductStatus.DRAFT,
        created_at=now,
        updated_at=now,
    )
    sku.status = SkuStatus.ASSIGNED
    sku.assigned_at = now
    return product


def _stored_relpath(planned: PlannedPhoto) -> str:
    """Where the processed copy lives: per-SKU folder, or ``_unassigned``."""
    slot = planned.slot
    if slot is None:
        candidate = planned.candidate
        name = image_service.orphan_filename(candidate.captured_at, candidate.sha256)
        return f"{image_service.UNASSIGNED_FOLDER}/{name}"
    return f"{slot.sku.code}/{image_service.stored_filename(planned.file_index)}"


def _apply(
    db: Session,
    plan: Sequence[PlannedPhoto],
    counts: ScanCounts,
    details: list[dict[str, Any]],
    *,
    paths: DataPaths,
    settings: Settings,
) -> list[Path]:
    """Write photos, product rows and derived files for a plan.

    Each photo gets its own savepoint: one corrupt JPEG (or a full disk) is recorded and
    skipped, and the rest of the batch still lands.

    The inbox original is *copied from*, never moved: it stays where it is until the scan
    commits, and the caller unlinks the paths returned here (see
    :func:`remove_consumed_inbox_files`). Nothing outside ``data/processed`` and
    ``data/derived`` is needed to serve a photo afterwards.
    """
    consumed: list[Path] = []
    for planned in plan:
        candidate = planned.candidate
        slot = planned.slot
        photo: Photo | None = None
        try:
            with db.begin_nested():
                if slot is not None and slot.product is None:
                    slot.product = _create_product(slot.sku)
                    db.add(slot.product)
                    db.flush()
                    counts.products_created += 1

                photo = Photo(
                    product_id=slot.product.id if slot is not None and slot.product else None,
                    status=planned.status,
                    original_path=str(candidate.path),
                    stored_path=_stored_relpath(planned),
                    filename=candidate.filename,
                    sha256=candidate.sha256,
                    file_size_bytes=candidate.path.stat().st_size,
                    captured_at=candidate.captured_at,
                    captured_at_source=candidate.captured_at_source,
                    sort_index=planned.sort_index,
                    is_primary=planned.is_primary,
                    is_qr_boundary=planned.is_qr_boundary,
                    qr_code=planned.qr_code,
                    ingested_at=utcnow(),
                )
                db.add(photo)
                db.flush()  # the thumbnail/AI paths embed photo.id
                image_service.process_and_store_photo(
                    photo,
                    candidate.path,
                    move_source=False,  # the inbox copy goes only after the commit
                    paths=paths,
                    settings=settings,
                )
                db.flush()
        except (ImageValidationError, OSError, ValueError) as exc:
            counts.error_count += 1
            counts.last_error = f"{candidate.filename}: {exc}"
            _add_detail(details, candidate, "error", message=str(exc))
            logger.warning("Could not ingest %s: %s", candidate.filename, exc)
            continue

        counts.files_processed += 1
        if photo.product_id is None:
            counts.photos_orphaned += 1
        elif photo.status is PhotoStatus.INGESTED:
            counts.photos_linked += 1
        consumable = settings.ingest_remove_consumed_inbox_files and _archive_copy_exists(
            paths, photo
        )
        _add_detail(details, candidate, "ingested", photo=photo, inbox_removed=consumable)
        if consumable:
            consumed.append(candidate.path)
    return consumed


def _finalise_run(
    run: IngestionRun,
    counts: ScanCounts,
    details: list[dict[str, Any]],
    status: IngestionStatus,
) -> None:
    """Persist the audit record: counters plus a per-file trail."""
    run.status = status
    run.finished_at = utcnow()
    run.files_seen = counts.files_seen
    run.files_processed = counts.files_processed
    run.photos_linked = counts.photos_linked
    run.photos_orphaned = counts.photos_orphaned
    run.products_created = counts.products_created
    run.duplicates_skipped = counts.duplicates_skipped
    run.error_count = counts.error_count
    run.last_error = counts.last_error
    run.details = {"items": details}


def _scan(
    db: Session,
    trigger: IngestionTrigger,
    dry_run: bool,
    paths: DataPaths,
    settings: Settings,
) -> ScanResult:
    """Body of a scan; the caller owns the session and the lock."""
    started_at = utcnow()
    candidates = _scan_candidates(paths, settings)
    counts = ScanCounts(files_seen=len(candidates))
    details: list[dict[str, Any]] = []

    run: IngestionRun | None = None
    if not dry_run:
        run = IngestionRun(
            trigger=trigger,
            status=IngestionStatus.RUNNING,
            started_at=started_at,
            files_seen=counts.files_seen,
        )
        db.add(run)
        db.flush()

    plan, redundant = _plan(db, candidates, details, counts, paths=paths, settings=settings)

    consumed: list[Path] = []
    run_id: int | None = None
    if dry_run:
        _summarise(plan, counts)
        status = IngestionStatus.COMPLETED
    else:
        consumed = _apply(db, plan, counts, details, paths=paths, settings=settings)
        consumed.extend(redundant)  # verified duplicates are spare copies as well
        status = (
            IngestionStatus.COMPLETED_WITH_ERRORS
            if counts.error_count
            else IngestionStatus.COMPLETED
        )
        assert run is not None
        _finalise_run(run, counts, details, status)
        db.flush()
        run_id = run.id

    return ScanResult(
        trigger=trigger,
        dry_run=dry_run,
        run_id=run_id,
        status=status,
        counts=counts,
        details=details,
        started_at=started_at,
        finished_at=utcnow(),
        consumed_sources=consumed,
    )


def scan_inbox(
    trigger: IngestionTrigger | str = IngestionTrigger.MANUAL,
    *,
    dry_run: bool = False,
    db: Session | None = None,
    paths: DataPaths | None = None,
    settings: Settings | None = None,
) -> ScanResult:
    """Ingest everything currently sitting in ``data/inbox``.

    Raises :class:`ScanInProgressError` when another scan holds the lock instead of
    queueing: a burst of watcher events should collapse into one scan, not a backlog.

    Inbox files are unlinked **after** the transaction commits, never during it: a failed or
    rolled-back scan leaves every original where it was. When a caller passes ``db`` it owns
    the commit, so it also owns the unlink — it gets the paths back on
    :attr:`ScanResult.consumed_sources` and calls :func:`remove_consumed_inbox_files` once it
    has committed.
    """
    trigger = IngestionTrigger(trigger)
    paths = paths or get_data_paths()
    settings = settings or get_settings()

    if not _SCAN_LOCK.acquire(blocking=False):
        raise ScanInProgressError()

    try:
        paths.inbox.mkdir(parents=True, exist_ok=True)
        if db is not None:
            return _scan(db, trigger, dry_run, paths, settings)
        with session_scope() as session:
            result = _scan(session, trigger, dry_run, paths, settings)
        # ``session_scope`` has committed by now, so the archive copies are durable and the
        # originals may go. A dry run never fills ``consumed_sources``.
        remove_consumed_inbox_files(result.consumed_sources, paths=paths)
        return result
    finally:
        _SCAN_LOCK.release()


def scan_is_running() -> bool:
    """True while a scan holds the single-flight lock (used for UI feedback)."""
    acquired = _SCAN_LOCK.acquire(blocking=False)
    if acquired:
        _SCAN_LOCK.release()
    return not acquired


# --------------------------------------------------------------------------- #
# Reads used by the API
# --------------------------------------------------------------------------- #
def get_run(db: Session, run_id: int) -> IngestionRun:
    """Fetch one ingestion run or raise :class:`NotFoundError`."""
    run = db.get(IngestionRun, run_id)
    if run is None:
        raise NotFoundError(f"Ingestion run {run_id} does not exist.", code="INGEST_RUN_NOT_FOUND")
    return run


def latest_run(db: Session) -> IngestionRun | None:
    """The most recent run, or ``None`` on a fresh install."""
    stmt = select(IngestionRun).order_by(IngestionRun.started_at.desc(), IngestionRun.id.desc())
    return db.scalars(stmt.limit(1)).first()


def list_runs(db: Session, *, page: int = 1, page_size: int = 20) -> tuple[list[IngestionRun], int]:
    """Newest-first page of ingestion runs."""
    page, page_size = _normalise_pagination(page, page_size)
    total = db.scalar(select(func.count(IngestionRun.id))) or 0
    stmt = (
        select(IngestionRun)
        .order_by(IngestionRun.started_at.desc(), IngestionRun.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(db.scalars(stmt)), int(total)


def list_orphans(db: Session, *, limit: int = 100) -> list[Photo]:
    """Photos parked in ``_unassigned`` (newest capture first)."""
    stmt = (
        select(Photo)
        .where(Photo.status == PhotoStatus.ORPHAN)
        .order_by(Photo.captured_at.desc(), Photo.id.desc())
        .limit(max(1, limit))
    )
    return list(db.scalars(stmt))


def orphan_count(db: Session) -> int:
    """Number of photos still parked in ``_unassigned``."""
    stmt = select(func.count(Photo.id)).where(Photo.status == PhotoStatus.ORPHAN)
    return int(db.scalar(stmt) or 0)


def _normalise_pagination(page: int, page_size: int) -> tuple[int, int]:
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 20), 200))
    return page, page_size


def _resolve_target_product(
    db: Session, *, sku_code: str | None, product_id: int | None
) -> tuple[Product, bool]:
    """Find (or create) the product an orphan should join."""
    if product_id is not None:
        product = db.get(Product, product_id)
        if product is None:
            raise NotFoundError(f"Product {product_id} does not exist.", code="PRODUCT_NOT_FOUND")
        return product, False

    assert sku_code is not None
    sku = db.scalar(select(Sku).where(Sku.code == sku_code))
    if sku is None:
        raise NotFoundError(f"SKU {sku_code!r} does not exist.", code="SKU_NOT_FOUND")
    if sku.status == SkuStatus.VOID:
        raise ConflictError(f"SKU {sku_code!r} is VOID and cannot receive photos.", code="SKU_VOID")
    if sku.product is not None:
        return sku.product, False

    product = _create_product(sku)
    db.add(product)
    db.flush()
    return product, True


def assign_orphan_photo(
    db: Session,
    photo_id: int,
    *,
    sku_code: str | None = None,
    product_id: int | None = None,
    paths: DataPaths | None = None,
) -> AssignmentResult:
    """Move an orphan photo into a product's folder and give it a ``sort_index``.

    Either ``sku_code`` (a ``GENERATED`` code creates its product on the fly) or
    ``product_id`` identifies the target. Reassigning an attached photo is a
    :class:`ConflictError`: photos move forward, never between products.
    """
    if not sku_code and product_id is None:
        raise ValidationAppError(
            "Provide either sku_code or product_id.", code="ASSIGNMENT_TARGET_REQUIRED"
        )

    photo = db.get(Photo, photo_id)
    if photo is None:
        raise NotFoundError(f"Photo {photo_id} does not exist.", code="PHOTO_NOT_FOUND")
    if photo.product_id is not None:
        raise ConflictError(
            "Photo is already attached to a product.",
            code="PHOTO_ALREADY_ASSIGNED",
            details={"product_id": photo.product_id},
        )

    product, created = _resolve_target_product(db, sku_code=sku_code, product_id=product_id)
    next_sort = (
        db.scalar(select(func.max(Photo.sort_index)).where(Photo.product_id == product.id)) or -1
    ) + 1
    is_primary = not _has_primary(db, product)

    image_service.move_stored_photo(
        photo,
        folder=product.sku_code,
        index=_next_file_index(db, product),
        paths=paths or get_data_paths(),
    )
    photo.product_id = product.id
    photo.sort_index = next_sort
    photo.is_primary = is_primary
    photo.status = PhotoStatus.INGESTED
    db.flush()

    logger.info(
        "Assigned orphan photo %s to %s (sort_index=%s, primary=%s)",
        photo.id,
        product.sku_code,
        next_sort,
        is_primary,
    )
    return AssignmentResult(
        photo=photo,
        product=product,
        sku_code=product.sku_code,
        is_primary=is_primary,
        product_created=created,
    )


# --------------------------------------------------------------------------- #
# Orphan deletion
# --------------------------------------------------------------------------- #
def _is_orphan(photo: Photo) -> bool:
    """The strict three-part orphan test shared by every delete path."""
    return (
        photo.status is PhotoStatus.ORPHAN
        and photo.product_id is None
        and not photo.is_qr_boundary
    )


def _require_orphan(photo: Photo) -> None:
    """Reject anything that is not a parked orphan (attached, label shot, other status)."""
    if _is_orphan(photo):
        return
    raise ConflictError(
        f"Photo {photo.id} is not a parked orphan and cannot be deleted from the tray.",
        code="PHOTO_NOT_AN_ORPHAN",
        details={
            "photo_id": photo.id,
            "status": photo.status.value,
            "product_id": photo.product_id,
        },
    )


def _snapshot_files(photo: Photo) -> DeletedPhotoFile:
    """Capture what cleanup needs while the row still exists."""
    return DeletedPhotoFile(photo_id=photo.id, stored_path=photo.stored_path)


def delete_orphan_photo(db: Session, photo_id: int) -> OrphanDeletion:
    """Delete one parked orphan's row and return its files for post-commit cleanup.

    The caller owns the transaction: nothing is unlinked here, so a failed commit leaves every
    file in place. The guard is strict — attached photos, label shots and any status other
    than ``ORPHAN`` are a :class:`ConflictError` (``409``).
    """
    photo = db.get(Photo, photo_id)
    if photo is None:
        raise NotFoundError(f"Photo {photo_id} does not exist.", code="PHOTO_NOT_FOUND")
    _require_orphan(photo)
    files = [_snapshot_files(photo)]
    db.delete(photo)
    db.flush()
    return OrphanDeletion(files=files, remaining_count=orphan_count(db))


def delete_orphan_photos(db: Session, photo_ids: Sequence[int]) -> OrphanDeletion:
    """Delete the chosen orphans atomically: one unknown or attached id rejects the batch."""
    wanted = list(dict.fromkeys(int(photo_id) for photo_id in photo_ids))
    if not wanted:
        raise ValidationAppError("Provide at least one photo id.", code="ORPHAN_IDS_REQUIRED")

    photos = list(db.scalars(select(Photo).where(Photo.id.in_(wanted)).order_by(Photo.id)))
    found = {photo.id for photo in photos}
    missing = [photo_id for photo_id in wanted if photo_id not in found]
    if missing:
        raise NotFoundError(
            f"Photo(s) not found: {', '.join(str(photo_id) for photo_id in missing)}.",
            code="PHOTO_NOT_FOUND",
            details={"missing_ids": missing},
        )

    invalid = [photo for photo in photos if not _is_orphan(photo)]
    if invalid:
        raise ConflictError(
            "Some of the selected photos are not parked orphans; nothing was deleted.",
            code="PHOTO_NOT_AN_ORPHAN",
            details={"photo_ids": [photo.id for photo in invalid]},
        )

    files = [_snapshot_files(photo) for photo in photos]
    for photo in photos:
        db.delete(photo)
    db.flush()
    return OrphanDeletion(files=files, remaining_count=orphan_count(db))


def delete_all_orphans(db: Session) -> OrphanDeletion:
    """Delete every parked orphan (server-side, not just the visible tray page)."""
    stmt = (
        select(Photo)
        .where(
            Photo.status == PhotoStatus.ORPHAN,
            Photo.product_id.is_(None),
            Photo.is_qr_boundary.is_(False),
        )
        .order_by(Photo.id)
    )
    photos = list(db.scalars(stmt))
    files = [_snapshot_files(photo) for photo in photos]
    for photo in photos:
        db.delete(photo)
    db.flush()
    return OrphanDeletion(files=files, remaining_count=orphan_count(db))


def remove_deleted_orphan_files(
    files: Sequence[DeletedPhotoFile], *, paths: DataPaths | None = None
) -> int:
    """Best-effort unlink of the files behind committed deletes; returns the failure count.

    Only ever called *after* the transaction committed: a rolled-back delete keeps its archive
    copy, thumbnail and vision copy on disk.
    """
    resolved = paths or get_data_paths()
    failed = 0
    for entry in files:
        try:
            image_service.remove_photo_artifacts(
                resolved, photo_id=entry.photo_id, stored_path=entry.stored_path
            )
        except Exception:  # noqa: BLE001 - cleanup must never fail the request
            failed += 1
            logger.warning(
                "Could not remove local files for deleted photo %s", entry.photo_id, exc_info=True
            )
    return failed


# --------------------------------------------------------------------------- #
# Duplicate entries → the photo they collided with, and the way out
# --------------------------------------------------------------------------- #
def _run_items(run: IngestionRun) -> list[Any]:
    """The raw per-file audit trail stored on a run (``[]`` when there is none)."""
    details = run.details
    if not isinstance(details, dict):
        return []
    items = details.get("items")
    return list(items) if isinstance(items, list) else []


def _run_file_entry(run: IngestionRun, file_index: int) -> dict[str, Any]:
    """The audit entry at ``file_index``, or a ``404`` when the run has no such line."""
    items = _run_items(run)
    entry = items[file_index] if 0 <= file_index < len(items) else None
    if not isinstance(entry, dict):
        raise NotFoundError(
            f"Ingestion run {run.id} has no file entry at index {file_index}.",
            code="INGEST_FILE_ENTRY_NOT_FOUND",
            details={"run_id": run.id, "file_index": file_index, "entries": len(items)},
        )
    return entry


def _find_duplicate_photo(
    db: Session, entry: Mapping[str, Any]
) -> tuple[Photo | None, str | None, str | None, dict[str, Any]]:
    """The row a ``duplicate`` entry collided with, plus a blocker when it cannot be found.

    Prefers what the scan recorded (``matched_photo_id``, then ``sha256``). Runs written before
    those keys existed name only the inbox file, so the last resort is ``photos.filename``,
    narrowed by ``original_path``: a tie or a miss is reported, never guessed — re-homing the
    wrong photo would silently strip a real listing photo from its product.
    """
    matched_id = entry.get("matched_photo_id")
    if isinstance(matched_id, int):
        photo = db.get(Photo, matched_id)
        if photo is not None:
            return photo, None, None, {}
        return (
            None,
            "DUPLICATE_MATCH_GONE",
            f"Photo {matched_id}, recorded as the match, no longer exists (its draft was "
            "deleted); drop the file in the inbox again to ingest it anew.",
            {"matched_photo_id": matched_id},
        )

    sha256 = entry.get("sha256")
    if isinstance(sha256, str) and sha256:
        photo = db.scalar(select(Photo).where(Photo.sha256 == sha256))
        if photo is not None:
            return photo, None, None, {}
        return (
            None,
            "DUPLICATE_MATCH_GONE",
            "The photo with this SHA-256 no longer exists (its draft was deleted); drop the "
            "file in the inbox again to ingest it anew.",
            {"sha256": sha256},
        )

    name = entry.get("file")
    if isinstance(name, str) and name:
        rows = list(db.scalars(select(Photo).where(Photo.filename == name).order_by(Photo.id)))
        narrowed = [row for row in rows if Path(row.original_path).name == name]
        candidates = narrowed or rows
        if len(candidates) == 1:
            return candidates[0], None, None, {}
        if len(candidates) > 1:
            return (
                None,
                "DUPLICATE_MATCH_AMBIGUOUS",
                f"{name} matches {len(candidates)} photos and this run did not record which "
                "one; drop the file in the inbox again so the next scan records its SHA-256.",
                {"photo_ids": [row.id for row in candidates]},
            )
    return (
        None,
        "DUPLICATE_MATCH_GONE",
        f"No photo matching {name or 'this file'} exists any more; it may have been deleted "
        "with its draft. Drop the file in the inbox again to ingest it anew.",
        {},
    )


def _duplicate_bytes(
    entry: Mapping[str, Any], photo: Photo, *, paths: DataPaths
) -> tuple[str, Path | None]:
    """Where the bytes that would move live: archive copy first, then a queued inbox original.

    The inbox is only ever used when its SHA-256 still matches ``photos.sha256``: the file that
    triggered the duplicate may have been unlinked (``inbox_removed``) or re-shot under the same
    name with different pixels, and neither may stand in for the archived photo. Only direct
    children of the inbox are considered, so no stored value can point outside it.
    """
    if _archive_copy_exists(paths, photo):
        return "archive", None
    names: list[str] = []
    for raw in (entry.get("file"), photo.filename, Path(photo.original_path).name):
        if isinstance(raw, str) and raw and Path(raw).name == raw and raw not in names:
            names.append(raw)
    for name in names:
        candidate = paths.inbox / name
        if not candidate.is_file():
            continue
        try:
            if image_service.compute_sha256(candidate) == photo.sha256:
                return "inbox", candidate
        except OSError as exc:
            logger.warning("Could not hash inbox file %s: %s", candidate, exc)
    return "missing", None


def _resolve_duplicate(
    db: Session, run: IngestionRun, file_index: int, *, paths: DataPaths
) -> DuplicateMatch:
    """Resolve one duplicate audit entry into the photo it collided with. Read-only.

    A non-duplicate line is a ``409`` (only a duplicate has a row to re-home); everything else
    comes back as a match carrying the blocker that would stop the move, or ``None``.
    """
    entry = _run_file_entry(run, file_index)
    raw_file = entry.get("file")
    raw_message = entry.get("message")
    name = raw_file if isinstance(raw_file, str) else ""
    message = raw_message if isinstance(raw_message, str) else None
    if entry.get("action") != "duplicate":
        raise ConflictError(
            f"{name or f'Entry {file_index}'} in run {run.id} was not skipped as a duplicate.",
            code="FILE_NOT_A_DUPLICATE",
            details={"run_id": run.id, "file_index": file_index, "action": entry.get("action")},
        )

    photo, blocker, blocker_message, blocker_details = _find_duplicate_photo(db, entry)
    if photo is None:
        return DuplicateMatch(
            file_index=file_index,
            file=name,
            message=message,
            blocker=blocker,
            blocker_message=blocker_message,
            blocker_details=blocker_details,
        )

    product = photo.product if photo.product_id is not None else None
    sku_code = product.sku_code if product is not None else None
    already_orphaned = _is_orphan(photo)
    source, inbox_path = _duplicate_bytes(entry, photo, paths=paths)

    if not already_orphaned:
        if photo.is_qr_boundary:
            blocker = "CANNOT_ORPHAN_LABEL_PHOTO"
            blocker_message = (
                f"Photo {photo.id} is the QR label shot that starts "
                f"{sku_code or 'a product'}; it is a grouping marker, never a listing photo."
            )
        elif product is not None and product.status in LIVE_PRODUCT_STATUSES:
            blocker = "PHOTO_ON_LIVE_PRODUCT"
            blocker_message = (
                f"{sku_code or f'Product #{product.id}'} is {product.status.value}; its photo is "
                "part of a listing eBay or Vinted may already hold."
            )
        elif source == "missing":
            blocker = "PHOTO_BYTES_MISSING"
            blocker_message = (
                f"Photo {photo.id} has no archive copy under processed/ and no matching original "
                "in the inbox, so there are no bytes to park."
            )

    return DuplicateMatch(
        file_index=file_index,
        file=name or photo.filename,
        message=message,
        photo=photo,
        product=product,
        sku_code=sku_code,
        blocker=blocker,
        blocker_message=blocker_message,
        blocker_details={"photo_id": photo.id, "product_id": photo.product_id} if blocker else {},
        already_orphaned=already_orphaned,
        requires_archive_confirmation=(
            blocker is None
            and not already_orphaned
            and product is not None
            and product.status is ProductStatus.ARCHIVED
        ),
        source=source,
        inbox_path=inbox_path,
    )


def _match_label(photo: Photo, product: Product | None, sku_code: str | None) -> str:
    """``SKU-0075 · EXCLUDED · DRAFT`` — what a duplicate collides with, at a glance."""
    if _is_orphan(photo):
        return "Orphan Tray"
    where = sku_code or (f"product #{product.id}" if product is not None else "no product")
    parts = [where, photo.status.value]
    if product is not None:
        parts.append(product.status.value)
    return " · ".join(parts)


def _slot_label(db: Session, product: Product | None, photo: Photo) -> str | None:
    """``photo 3 of 4`` while the photo is one of the product's listing photos.

    An ``EXCLUDED`` photo and the QR label shot are not part of the listing order, so they have
    no slot to lose: promising "photo 3 of 4" for one would be a lie in the confirmation dialog.
    """
    if product is None or photo.product_id != product.id:
        return None
    if photo.is_qr_boundary or photo.status not in listing_service.ACTIVE_PHOTO_STATUSES:
        return None
    ordered = listing_service.active_photos(db, product)
    for position, candidate in enumerate(ordered, start=1):
        if candidate.id == photo.id:
            return f"photo {position} of {len(ordered)}"
    return None


def list_run_files(
    db: Session, run_id: int, *, paths: DataPaths | None = None
) -> list[RunFileResolution]:
    """Every audit entry of a run, with duplicate matches resolved against the database.

    The stored trail is immutable, so this is what makes an old run actionable: each
    ``duplicate`` line gains the photo it collided with, the SKU/product it currently sits on,
    its slot, and either ``can_allow_orphan`` or the ``reason`` the button stays disabled.
    """
    resolved = paths or get_data_paths()
    run = get_run(db, run_id)
    resolutions: list[RunFileResolution] = []
    for index, raw in enumerate(_run_items(run)):
        entry = dict(raw) if isinstance(raw, dict) else {}
        match = (
            _resolve_duplicate(db, run, index, paths=resolved)
            if entry.get("action") == "duplicate"
            else None
        )
        photo = match.photo if match is not None else None
        resolutions.append(
            RunFileResolution(
                index=index,
                entry=entry,
                match=match,
                label=(
                    _match_label(photo, match.product, match.sku_code)
                    if match is not None and photo is not None
                    else None
                ),
                slot=(
                    _slot_label(db, match.product, photo)
                    if match is not None and photo is not None
                    else None
                ),
            )
        )
    return resolutions


def allow_duplicate_to_orphans(
    db: Session,
    run_id: int,
    file_index: int,
    *,
    confirm_archived: bool = False,
    paths: DataPaths | None = None,
) -> AllowOrphanResult:
    """Re-home the photo a duplicate entry collided with into the orphan tray.

    "Allow to orphans" cannot create a second row: ``photos.sha256`` is UNIQUE and holds the
    ingestion dedup key, and the archive JPEG is a re-encode whose own hash is not that key. So
    the *existing* row is detached from its product, flipped to ``ORPHAN`` and its archive copy
    moved to ``processed/_unassigned`` — the state a photo that never saw a label ends up in,
    and the only state the tray can assign from. Thumbnail, vision copy, ``revision`` (hence
    ``media_version``) and the SHA-256 all stay, so cached media URLs keep working and a re-drop
    of the same file still dedupes — against an orphan now.

    The order is deliberate: every guard runs, and the row is detached and flushed, *before* a
    byte moves, so a refusal leaves both the database and ``data/processed`` untouched. The
    caller owns the transaction and must commit before responding, after which
    :func:`list_run_files` reports ``already_orphaned`` for the same entry.

    An ``EXCLUDED`` photo is handled like any other: it never took part in the listing order, so
    detaching it leaves the product's sequence and primary photo exactly as they were.
    """
    resolved = paths or get_data_paths()
    run = get_run(db, run_id)
    match = _resolve_duplicate(db, run, file_index, paths=resolved)
    photo = match.photo

    if match.blocker is not None or photo is None:
        raise ConflictError(
            match.blocker_message or "The matched photo cannot be moved to the orphan tray.",
            code=match.blocker or "PHOTO_NOT_ALLOWED_TO_ORPHAN",
            details=match.blocker_details,
        )
    if match.already_orphaned:
        return AllowOrphanResult(
            run_id=run.id,
            file_index=file_index,
            file=match.file,
            photo=photo,
            previous_photo_status=photo.status.value,
            previous_product_id=None,
            previous_sku_code=None,
            previous_product_status=None,
            detached=False,
            already_orphaned=True,
            sourced_from=match.source or "missing",
            product_photo_count=0,
            product_unapproved=False,
            orphan_count=orphan_count(db),
        )

    product = match.product
    if match.requires_archive_confirmation and not confirm_archived:
        assert product is not None
        raise ConflictError(
            f"{match.sku_code or f'Product #{product.id}'} is ARCHIVED; confirm that its photo "
            "should leave the archived product.",
            code="ARCHIVED_CONFIRM_REQUIRED",
            details={"photo_id": photo.id, "product_id": product.id, "sku_code": match.sku_code},
        )

    # Refuse before touching either side: the move must never replace another orphan's file.
    destination_rel = image_service.unassigned_relpath(photo)
    destination = resolved.processed / destination_rel
    current = image_service.processed_file(resolved, photo.stored_path)
    if destination.exists() and current.resolve() != destination.resolve():
        raise ConflictError(
            f"processed/{destination_rel} already holds a different photo; nothing was moved.",
            code="ORPHAN_FILE_COLLISION",
            details={"photo_id": photo.id, "destination": destination_rel},
        )

    previous_photo_status = photo.status.value
    previous_product_id = photo.product_id
    previous_sku_code = match.sku_code
    previous_product_status = product.status.value if product is not None else None
    # No archive copy but the original is still queued: rebuild it from those verified bytes.
    if match.source == "inbox" and match.inbox_path is not None:
        try:
            image_service.process_and_store_photo(
                photo, match.inbox_path, move_source=False, paths=resolved
            )
        except ImageValidationError as exc:
            raise ConflictError(
                f"The queued inbox copy of photo {photo.id} could not be read: {exc}",
                code="PHOTO_BYTES_UNREADABLE",
                details={"photo_id": photo.id, "inbox_file": match.inbox_path.name},
            ) from exc

    photo.product_id = None
    photo.status = PhotoStatus.ORPHAN
    photo.sort_index = 0
    photo.is_primary = False
    photo.updated_at = utcnow()
    db.flush()

    detachment = (
        listing_service.resequence_after_photo_detached(db, product)
        if product is not None
        else None
    )

    try:
        stored_path = image_service.move_photo_to_unassigned(photo, paths=resolved)
    except FileExistsError as exc:  # pragma: no cover - the pre-check above covers this
        raise ConflictError(
            f"processed/{destination_rel} already holds a different photo; nothing was moved.",
            code="ORPHAN_FILE_COLLISION",
            details={"photo_id": photo.id, "destination": destination_rel},
        ) from exc
    db.flush()

    logger.info(
        "Allowed duplicate photo %s to the orphan tray: %s %s -> %s (bytes from %s)",
        photo.id,
        previous_sku_code or "no product",
        previous_photo_status,
        stored_path,
        match.source,
    )
    return AllowOrphanResult(
        run_id=run.id,
        file_index=file_index,
        file=match.file,
        photo=photo,
        previous_photo_status=previous_photo_status,
        previous_product_id=previous_product_id,
        previous_sku_code=previous_sku_code,
        previous_product_status=previous_product_status,
        detached=previous_product_id is not None,
        already_orphaned=False,
        sourced_from=match.source or "archive",
        product_photo_count=detachment.photo_count if detachment is not None else 0,
        product_unapproved=detachment.unapproved if detachment is not None else False,
        orphan_count=orphan_count(db),
    )



# --------------------------------------------------------------------------- #
# Inbox consumption
# --------------------------------------------------------------------------- #
def remove_consumed_inbox_files(
    sources: Sequence[Path], *, paths: DataPaths | None = None
) -> int:
    """Best-effort unlink of inbox files whose bytes are already archived; returns the failures.

    Only ever called *after* the scan committed: a rolled-back scan keeps its originals, and a
    crash between the commit and this call leaves a redundant copy that the next scan reports as
    a verified duplicate and removes.

    The guard is strict: only a direct child of ``paths.inbox`` is touched, so a wrong caller
    can never delete anything outside the intake folder.
    """
    resolved = paths or get_data_paths()
    inbox_root = resolved.inbox.resolve()
    failed = 0
    for source in sources:
        try:
            if source.parent.resolve() != inbox_root:
                failed += 1
                logger.warning("Refusing to remove %s: not a direct child of the inbox", source)
                continue
            source.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - cleanup must never fail the scan
            failed += 1
            logger.warning("Could not remove consumed inbox file %s", source, exc_info=True)
    return failed
