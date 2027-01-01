"""SKU issuance: counter allocation, label batches and voiding.

Numbers are handed out by a dedicated ``sku_sequences`` counter row, never by
``MAX(code) + 1`` (plan D4). Allocation is a single ``UPDATE … RETURNING`` inside the
caller's transaction, so two label batches created at the same time can never collide:

* the insert is ``ON CONFLICT DO NOTHING``, which also auto-creates custom prefixes
  (``BAG-0001`` …) without a separate migration or seed row;
* the update increments the counter by the whole batch size and returns the value
  *after* the increment, so ``start_number = next_number - count``.

Voiding never rewinds the counter: a voided code is burnt forever, which is what makes
"codes are never reused on physical items" hold.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, selectinload

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationAppError
from app.db.base import utcnow
from app.db.enums import SkuStatus
from app.models.sku import Sku, SkuBatch, SkuSequence

#: Schema limits (mirrors the CHECK constraints in ``app/models/sku.py``).
MIN_COUNT = 1
MAX_COUNT = 500
MIN_PADDING = 1
MAX_PADDING = 10
MAX_PREFIX_LENGTH = 16
MAX_SEPARATOR_LENGTH = 4
MIN_QR_SIZE_MM = 10
MAX_QR_SIZE_MM = 60
MAX_CODE_LENGTH = 64

#: On-demand printing caps (``POST /skus/labels.pdf``): SKUs named in one request, copies of
#: one SKU, and the total labels a single PDF may carry (the renderer's own ceiling).
MAX_LABEL_ITEMS = 200
MAX_LABEL_COPIES = 50
MAX_LABELS_PER_REQUEST = 500

_PREFIX_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_-]*$")

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


def format_code(prefix: str, separator: str, number: int, padding: int) -> str:
    """``('SKU', '-', 1, 4)`` → ``'SKU-0001'``."""
    return f"{prefix}{separator}{number:0{padding}d}"


# --------------------------------------------------------------------------- validation


def normalise_prefix(prefix: str) -> str:
    """Upper-case and validate a SKU prefix (``sku`` → ``SKU``)."""
    cleaned = (prefix or "").strip().upper()
    if not cleaned:
        raise ValidationAppError(
            "A SKU prefix is required.", details={"prefix": "must not be blank"}
        )
    if len(cleaned) > MAX_PREFIX_LENGTH:
        raise ValidationAppError(
            f"A SKU prefix may be at most {MAX_PREFIX_LENGTH} characters.",
            details={"prefix": f"max length is {MAX_PREFIX_LENGTH}"},
        )
    if not _PREFIX_PATTERN.match(cleaned):
        raise ValidationAppError(
            "A SKU prefix may only contain letters, digits, underscores and dashes.",
            details={"prefix": "allowed characters: A-Z 0-9 _ -"},
        )
    return cleaned


def _validate_separator(separator: str) -> str:
    if len(separator) > MAX_SEPARATOR_LENGTH:
        raise ValidationAppError(
            f"A separator may be at most {MAX_SEPARATOR_LENGTH} characters.",
            details={"separator": f"max length is {MAX_SEPARATOR_LENGTH}"},
        )
    return separator


def _validate_count(count: int) -> int:
    if count < MIN_COUNT or count > MAX_COUNT:
        raise ValidationAppError(
            f"A batch must contain between {MIN_COUNT} and {MAX_COUNT} labels.",
            details={"count": f"must be between {MIN_COUNT} and {MAX_COUNT}"},
        )
    return count


def _validate_padding(padding: int) -> int:
    if padding < MIN_PADDING or padding > MAX_PADDING:
        raise ValidationAppError(
            f"Padding must be between {MIN_PADDING} and {MAX_PADDING} digits.",
            details={"padding": f"must be between {MIN_PADDING} and {MAX_PADDING}"},
        )
    return padding


def _validate_qr_size(qr_size_mm: int) -> int:
    if qr_size_mm < MIN_QR_SIZE_MM or qr_size_mm > MAX_QR_SIZE_MM:
        raise ValidationAppError(
            f"QR size must be between {MIN_QR_SIZE_MM} and {MAX_QR_SIZE_MM} mm.",
            details={"qr_size_mm": f"must be between {MIN_QR_SIZE_MM} and {MAX_QR_SIZE_MM}"},
        )
    return qr_size_mm


def _validate_layout(layout: str) -> str:
    # Imported lazily: ``label_service`` pulls in reportlab, which no read path needs.
    from app.services.label_service import LAYOUT_PRESETS

    if layout not in LAYOUT_PRESETS:
        raise ValidationAppError(
            f"Unknown label layout {layout!r}.",
            details={"layout": f"must be one of: {', '.join(sorted(LAYOUT_PRESETS))}"},
        )
    return layout


# ---------------------------------------------------------------------------- allocation


def allocate_sequence(
    db: Session,
    *,
    prefix: str,
    count: int,
    separator: str | None = None,
    padding: int | None = None,
    settings: Settings | None = None,
) -> tuple[int, int, str, int]:
    """Reserve ``count`` consecutive numbers for ``prefix``.

    Returns ``(start_number, end_number, separator, padding)`` where separator and
    padding are the *effective* values stored on the counter row (caller overrides win,
    otherwise an existing row keeps its own settings).

    Must run inside the transaction that also writes the SKUs, so a failure rolls the
    counter back with them.
    """
    resolved = settings or get_settings()
    seed_separator = separator if separator is not None else resolved.sku_separator
    seed_padding = padding if padding is not None else resolved.sku_default_padding
    now = utcnow()

    # Creates the counter lazily for custom prefixes; a no-op when it already exists.
    db.execute(
        sqlite_insert(SkuSequence)
        .values(
            prefix=prefix,
            separator=seed_separator,
            padding=seed_padding,
            next_number=1,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["prefix"])
    )

    # One atomic increment for the whole batch: the write lock is held from here until
    # commit, so a concurrent batch waits (busy_timeout) and receives the next range.
    allocated = db.execute(
        sa.update(SkuSequence)
        .where(SkuSequence.prefix == prefix)
        .values(
            next_number=SkuSequence.next_number + count,
            separator=func.coalesce(separator, SkuSequence.separator),
            padding=func.coalesce(padding, SkuSequence.padding),
            updated_at=now,
        )
        .returning(SkuSequence.next_number, SkuSequence.separator, SkuSequence.padding)
    ).one()

    next_number = int(allocated[0])
    effective_separator = str(allocated[1])
    effective_padding = int(allocated[2])
    start_number = next_number - count
    return start_number, next_number - 1, effective_separator, effective_padding


# -------------------------------------------------------------------------------- writes


def create_batch(
    db: Session,
    *,
    count: int,
    prefix: str | None = None,
    separator: str | None = None,
    padding: int | None = None,
    layout: str | None = None,
    qr_size_mm: int | None = None,
    include_text: bool = True,
    label: str | None = None,
    settings: Settings | None = None,
) -> SkuBatch:
    """Allocate ``count`` codes and persist the batch plus its SKUs.

    The caller owns the transaction (commit/rollback), so a failing request can never
    burn a range of numbers.
    """
    resolved = settings or get_settings()
    _validate_count(count)
    resolved_prefix = normalise_prefix(
        prefix if prefix is not None else resolved.sku_default_prefix
    )
    resolved_layout = _validate_layout(layout if layout is not None else resolved.label_layout)
    resolved_qr_size = _validate_qr_size(
        qr_size_mm if qr_size_mm is not None else resolved.label_qr_size_mm
    )
    if padding is not None:
        _validate_padding(padding)
    if separator is not None:
        _validate_separator(separator)
    if label is not None:
        label = label.strip() or None

    start, end, effective_separator, effective_padding = allocate_sequence(
        db,
        prefix=resolved_prefix,
        count=count,
        separator=separator,
        padding=padding,
        settings=resolved,
    )

    batch = SkuBatch(
        label=label,
        prefix=resolved_prefix,
        separator=effective_separator,
        start_number=start,
        count=count,
        padding=effective_padding,
        layout=resolved_layout,
        qr_size_mm=resolved_qr_size,
        include_text=include_text,
    )
    db.add(batch)
    db.flush()  # assign batch.id before the SKUs reference it

    for number in range(start, end + 1):
        db.add(
            Sku(
                code=format_code(resolved_prefix, effective_separator, number, effective_padding),
                prefix=resolved_prefix,
                sequence_number=number,
                batch_id=batch.id,
                status=SkuStatus.GENERATED,
            )
        )

    db.flush()
    db.refresh(batch)
    return batch


def void_sku(db: Session, code: str) -> Sku:
    """Mark an unused SKU ``VOID`` (never a code that has been assigned to a product).

    Voiding is idempotent: an already-voided code is returned untouched and keeps its
    original ``voided_at``.
    """
    sku = get_sku(db, code)
    if sku.status is SkuStatus.ASSIGNED:
        raise ConflictError(
            f"SKU {sku.code} is already assigned to a product and cannot be voided.",
            code="SKU_ASSIGNED",
            details={"code": sku.code, "status": sku.status.value},
        )
    if sku.status is SkuStatus.VOID:
        return sku

    sku.status = SkuStatus.VOID
    sku.voided_at = utcnow()
    db.flush()
    return sku


def void_unassigned_in_batch(db: Session, batch_id: int) -> list[Sku]:
    """Void every still-``GENERATED`` SKU of a batch (codes are burnt, not recycled)."""
    batch = get_batch(db, batch_id)
    now = utcnow()
    voided = [sku for sku in batch.skus if sku.status is SkuStatus.GENERATED]
    for sku in voided:
        sku.status = SkuStatus.VOID
        sku.voided_at = now
    if voided:
        db.flush()
    return voided


# --------------------------------------------------------------------------------- reads


def get_batch(db: Session, batch_id: int) -> SkuBatch:
    """Fetch a batch with its SKUs, or raise :class:`NotFoundError`."""
    batch = db.execute(
        select(SkuBatch).where(SkuBatch.id == batch_id).options(selectinload(SkuBatch.skus))
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError(f"Label batch {batch_id} does not exist.", code="BATCH_NOT_FOUND")
    return batch


def list_batches(
    db: Session, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE
) -> tuple[list[SkuBatch], int]:
    """Newest-first page of label batches plus the total count."""
    page, page_size = _normalise_pagination(page, page_size)
    total = int(db.execute(select(func.count()).select_from(SkuBatch)).scalar_one())
    batches = list(
        db.execute(
            select(SkuBatch)
            .options(selectinload(SkuBatch.skus))
            .order_by(SkuBatch.created_at.desc(), SkuBatch.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    return batches, total


def list_skus(
    db: Session,
    *,
    status: SkuStatus | None = None,
    q: str | None = None,
    batch_id: int | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[list[Sku], int]:
    """Filtered, newest-first page of SKUs plus the total count."""
    page, page_size = _normalise_pagination(page, page_size)

    conditions = []
    if status is not None:
        conditions.append(Sku.status == status)
    if batch_id is not None:
        conditions.append(Sku.batch_id == batch_id)
    if q and q.strip():
        needle = f"%{q.strip().lower()}%"
        conditions.append(
            or_(func.lower(Sku.code).like(needle), func.lower(Sku.prefix).like(needle))
        )

    where = sa.and_(*conditions) if conditions else sa.true()
    total = int(db.execute(select(func.count()).select_from(Sku).where(where)).scalar_one())
    skus = list(
        db.execute(
            select(Sku)
            .where(where)
            # Newest issuance first: ids ascend with creation, so this groups a batch
            # together while staying prefix-independent.
            .order_by(Sku.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    return skus, total


def get_sku(db: Session, code: str) -> Sku:
    """Fetch one SKU (with its linked product) by code, or raise :class:`NotFoundError`."""
    normalised = (code or "").strip().upper()
    sku = db.execute(
        select(Sku).where(func.upper(Sku.code) == normalised).options(selectinload(Sku.product))
    ).scalar_one_or_none()
    if sku is None:
        raise NotFoundError(f"SKU {code!r} does not exist.", code="SKU_NOT_FOUND")
    return sku


# ------------------------------------------------------------------ on-demand printing


def ensure_printable(sku: Sku) -> Sku:
    """Refuse a ``VOID`` label: the code is burnt, so its label could never be scanned in."""
    if sku.status is SkuStatus.VOID:
        raise ConflictError(
            f"SKU {sku.code} is VOID — a voided code is burnt and is never reprinted.",
            code="SKU_VOID",
            details={"codes": [sku.code], "status": sku.status.value},
        )
    return sku


def resolve_label_options(
    layout: str | None, qr_size_mm: int | None, settings: Settings | None = None
) -> tuple[str, int]:
    """Layout + QR size for a print, falling back to the configured defaults."""
    resolved = settings or get_settings()
    return (
        _validate_layout(layout if layout is not None else resolved.label_layout),
        _validate_qr_size(qr_size_mm if qr_size_mm is not None else resolved.label_qr_size_mm),
    )


def resolve_label_codes(db: Session, items: Sequence[tuple[str, int]]) -> list[str]:
    """Expand ``(code, copies)`` pairs into the exact code list to print, in request order.

    One query for the whole request: every unknown code is reported at once (not just the
    first) and any ``VOID`` code blocks the whole print. Copies repeat a code so they land in
    adjacent cells — the sheet reads in the order the operator picked.
    """
    wanted = [
        ((code or "").strip().upper(), copies) for code, copies in items if (code or "").strip()
    ]
    if not wanted:
        raise ValidationAppError(
            "Send at least one SKU code to print.", details={"items": "must not be empty"}
        )

    codes = [code for code, _ in wanted]
    rows = db.execute(select(Sku).where(func.upper(Sku.code).in_(codes))).scalars().all()
    by_code = {sku.code.upper(): sku for sku in rows}

    missing = sorted({code for code in codes if code not in by_code})
    if missing:
        raise NotFoundError(
            f"Unknown SKU code(s): {', '.join(missing)}.",
            code="SKU_NOT_FOUND",
            details={"missing": missing},
        )

    voided = sorted(
        {by_code[code].code for code in codes if by_code[code].status is SkuStatus.VOID}
    )
    if voided:
        raise ConflictError(
            f"SKU {', '.join(voided)} is VOID — a voided code is burnt and is never reprinted.",
            code="SKU_VOID",
            details={"codes": voided, "status": SkuStatus.VOID.value},
        )

    return [by_code[code].code for code, copies in wanted for _ in range(copies)]


# ------------------------------------------------------------------------------- helpers


def _normalise_pagination(page: int, page_size: int) -> tuple[int, int]:
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))
    return page, page_size


def status_counts(skus: list[Sku]) -> dict[SkuStatus, int]:
    """Count SKUs per status, with every status present (zeroed when absent)."""
    counts = Counter(sku.status for sku in skus)
    return {status: counts.get(status, 0) for status in SkuStatus}


def batch_page_count(count: int, layout: str) -> int:
    """How many PDF pages ``count`` labels need on ``layout``."""
    from app.services.label_service import page_count

    return page_count(layout, count)
