"""Domain enumerations and the shared SQLAlchemy enum column helper.

All enums are string enums whose *values* are the exact uppercase tokens stored in the
database (``TEXT`` column + ``CHECK`` constraint, per the plan). Using
``sa.Enum(native_enum=False, create_constraint=True)`` keeps the database honest without
Postgres-specific ``CREATE TYPE`` semantics.
"""

from __future__ import annotations

import enum

import sqlalchemy as sa


def enum_type(enum_cls: type[enum.StrEnum], constraint_name: str, *, length: int = 32) -> sa.Enum:
    """Build a VARCHAR + CHECK column type for ``enum_cls``."""
    return sa.Enum(
        enum_cls,
        native_enum=False,
        length=length,
        create_constraint=True,
        validate_strings=True,
        name=constraint_name,
        values_callable=lambda cls: [member.value for member in cls],
    )


def enum_values(enum_cls: type[enum.StrEnum]) -> list[str]:
    """All stored values for ``enum_cls``, in declaration order."""
    return [member.value for member in enum_cls]


class SkuStatus(enum.StrEnum):
    GENERATED = "GENERATED"
    ASSIGNED = "ASSIGNED"
    VOID = "VOID"


class ProductStatus(enum.StrEnum):
    DRAFT = "DRAFT"
    APPROVED = "APPROVED"
    PUBLISHING = "PUBLISHING"
    PUBLISH_FAILED = "PUBLISH_FAILED"
    PUBLISHED = "PUBLISHED"
    SOLD = "SOLD"
    ENDED = "ENDED"
    ARCHIVED = "ARCHIVED"


class PhotoStatus(enum.StrEnum):
    """Photo lifecycle (PLAN §3.4).

    ``ORPHAN`` — arrived before any valid QR label, parked in ``processed/_unassigned``.
    ``INGESTED`` — attached to a product and part of its listing image set.
    ``EXCLUDED`` — kept locally but never published (the QR label shot itself).
    """

    ORPHAN = "ORPHAN"
    INGESTED = "INGESTED"
    EXCLUDED = "EXCLUDED"
    UPLOADED = "UPLOADED"
    UPLOAD_FAILED = "UPLOAD_FAILED"


class CapturedAtSource(enum.StrEnum):
    """Where ``photos.captured_at`` came from, in order of trustworthiness."""

    EXIF = "EXIF"
    FILENAME = "FILENAME"
    MTIME = "MTIME"


class IngestionTrigger(enum.StrEnum):
    """What kicked off an ingestion run."""

    WATCH = "WATCH"
    STARTUP = "STARTUP"
    MANUAL = "MANUAL"


class IngestionStatus(enum.StrEnum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_ERRORS = "COMPLETED_WITH_ERRORS"
    FAILED = "FAILED"


class AiGenerationStatus(enum.StrEnum):
    """Lifecycle of one vision call (PLAN.md §3.3: ``SUCCESS`` / ``ERROR``).

    ``VALIDATION_FAILED`` was Step 1's extra state; a schema violation is now simply an
    ``ERROR`` whose ``error_code`` says ``VISION_SCHEMA_INVALID``.
    """

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    ERROR = "ERROR"


class AiTrigger(enum.StrEnum):
    """What asked for a generation.

    ``PIPELINE`` — the ingestion worker will use it in a later step;
    ``MANUAL`` — one product generated from the review UI;
    ``BULK`` — a ``POST /api/v1/ai/jobs`` batch;
    ``RETRY`` — a re-run after a failure.
    """

    PIPELINE = "PIPELINE"
    MANUAL = "MANUAL"
    BULK = "BULK"
    RETRY = "RETRY"


class PublishRunMode(enum.StrEnum):
    """``DRY_RUN`` validates and simulates; ``LIVE`` talks to R2 and eBay."""

    DRY_RUN = "DRY_RUN"
    LIVE = "LIVE"


class PublishRunStatus(enum.StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_ERRORS = "COMPLETED_WITH_ERRORS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class PublishStage(enum.StrEnum):
    """The four write stages of a run (PLAN.md §3.3 ``publish_items.stage``)."""

    IMAGE_UPLOAD = "IMAGE_UPLOAD"
    INVENTORY_ITEM = "INVENTORY_ITEM"
    OFFER = "OFFER"
    PUBLISH = "PUBLISH"
    DONE = "DONE"


class PublishItemStatus(enum.StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class EbayPolicyType(enum.StrEnum):
    FULFILLMENT = "FULFILLMENT"
    PAYMENT = "PAYMENT"
    RETURN = "RETURN"


class OfferStatus(enum.StrEnum):
    """Lifecycle of one eBay offer (PLAN.md §3.3 ``product_listings.offer_status``)."""

    CREATED = "CREATED"
    PUBLISHED = "PUBLISHED"
    ENDED = "ENDED"
    SOLD = "SOLD"
    SUSPENDED = "SUSPENDED"
    ERROR = "ERROR"


class AdStatus(enum.StrEnum):
    """Lifecycle of one Promoted Listings ad (``product_listings.ad_status``).

    eBay reports ``ACTIVE`` / ``PAUSED`` / ``ENDED``; ``REMOVED`` is what we write after an
    explicit Remove succeeds and ``UNKNOWN`` is any status eBay adds that we do not know yet.
    ``NULL`` on the row means "never promoted / not read yet".
    """

    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    ENDED = "ENDED"
    REMOVED = "REMOVED"
    UNKNOWN = "UNKNOWN"


class ListingFormat(enum.StrEnum):
    FIXED_PRICE = "FIXED_PRICE"
    AUCTION = "AUCTION"


class NotificationProcessStatus(enum.StrEnum):
    PENDING = "PENDING"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"
    IGNORED = "IGNORED"


class StatusActor(enum.StrEnum):
    SYSTEM = "SYSTEM"
    USER = "USER"
    EBAY = "EBAY"
    AI = "AI"


class AspectMode(enum.StrEnum):
    FREE_TEXT = "FREE_TEXT"
    SELECTION_ONLY = "SELECTION_ONLY"


class AspectCardinality(enum.StrEnum):
    SINGLE = "SINGLE"
    MULTI = "MULTI"


class SyncScope(enum.StrEnum):
    """Which slice of the catalogue one inventory sync reconciled."""

    CATALOGUE = "CATALOGUE"
    SELECTED = "SELECTED"
    SINGLE = "SINGLE"


class SyncRunStatus(enum.StrEnum):
    """Lifecycle of one ``inventory_sync_runs`` audit row."""

    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_ERRORS = "COMPLETED_WITH_ERRORS"
    FAILED = "FAILED"


class SyncTrigger(enum.StrEnum):
    """Who kicked off a sync run: an operator or the background worker."""

    MANUAL = "MANUAL"
    WORKER = "WORKER"


class SyncChangeKind(enum.StrEnum):
    """What kind of Seller Hub difference one ``listing_sync_changes`` row describes."""

    PRICE = "PRICE"
    QUANTITY = "QUANTITY"
    STATUS = "STATUS"
    CONTENT = "CONTENT"
    LISTING_MISSING = "LISTING_MISSING"


class BackupTrigger(enum.StrEnum):
    """Who started a database backup: the daily worker or the operator's button."""

    SCHEDULED = "SCHEDULED"
    MANUAL = "MANUAL"


class BackupStatus(enum.StrEnum):
    """Lifecycle of one ``backup_runs`` audit row."""

    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class SyncChangeResolution(enum.StrEnum):
    """How a recorded change was settled (``CONFLICT`` is the one still-open state)."""

    APPLIED_FROM_EBAY = "APPLIED_FROM_EBAY"
    CONFLICT = "CONFLICT"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    PULLED_LOCALLY = "PULLED_LOCALLY"
    PUSHED_TO_EBAY = "PUSHED_TO_EBAY"
    MARKED_ENDED = "MARKED_ENDED"
    AUTO_RESOLVED = "AUTO_RESOLVED"


class VintedOrderLifecycle(enum.StrEnum):
    """Where one Vinted order sits in the seller's money cycle.

    ``IN_TRANSIT`` — paid, not delivered yet.
    ``DELIVERED_HOLD`` — delivered/completed, inside the clear window
    (``estimated_clear_at``): the payout has not landed yet.
    ``CLEARED_AVAILABLE`` — the hold elapsed; the payout is available.
    ``WITHDRAWN`` — reserved for Phase 2 (a manual withdrawal marker); no Dotb status
    maps to it in Phase 1A.
    ``RETURNED_REFUNDED`` — a return / refund is in progress or done.
    ``CANCELLED`` — the order was cancelled.
    """

    IN_TRANSIT = "IN_TRANSIT"
    DELIVERED_HOLD = "DELIVERED_HOLD"
    CLEARED_AVAILABLE = "CLEARED_AVAILABLE"
    WITHDRAWN = "WITHDRAWN"
    RETURNED_REFUNDED = "RETURNED_REFUNDED"
    CANCELLED = "CANCELLED"


class VintedInvoiceDocType(enum.StrEnum):
    """Which document a ``vinted_invoices`` row is (Phase 1B writes these)."""

    INVOICE = "INVOICE"
    CREDIT_NOTE = "CREDIT_NOTE"


class VintedVatTreatment(enum.StrEnum):
    """How one Vinted line is treated for VAT on the invoice (Phase 1B, migration 0019).

    ``STANDARD`` — UK standard rate (20% unless the invoicing settings say otherwise).
    ``ZERO`` — zero-rated (0%): books, children's clothes and the other zero-rated lines an
    owner puts in ``accounting.vinted_invoicing.zero_rated_catalog_ids`` or sets per product.
    A blank/unknown stored value is treated as *unset* and resolves to ``STANDARD`` (fail
    safe: never under-charge VAT by accident).
    """

    STANDARD = "STANDARD"
    ZERO = "ZERO"


class VintedEventStatus(enum.StrEnum):
    """Lifecycle of one mirrored Dotb event (polled or pushed by webhook)."""

    PENDING = "PENDING"
    PROCESSED = "PROCESSED"
    IGNORED = "IGNORED"
    FAILED = "FAILED"


class VintedListingSource(enum.StrEnum):
    """Where a ``vinted_listings`` row came from (migration 0026).

    ``LOCAL`` — created here from a local product (a Dotb pending item we own).
    ``MIRROR`` — read back from Vinted/Dotb (the Stage 2B wardrobe mirror).
    """

    LOCAL = "LOCAL"
    MIRROR = "MIRROR"


class VintedListingStatus(enum.StrEnum):
    """How far one ``vinted_listings`` row has got towards being live on Vinted.

    ``LOCAL`` — the row exists locally only; nothing has been sent to Dotb yet.
    ``PENDING`` — a Dotb pending item exists (``dotb_item_id`` set) but it is not on Vinted
    and has no Vinted draft: editable through ``PATCH /items/{id}``.
    ``VINTED_DRAFT`` — a Vinted-side draft exists (``POST /items/{id}/schedule`` with
    ``publish: false``); one-way: the item is ``imported`` and the API can no longer edit it.
    ``SCHEDULED`` — a publish is queued for ``publish_at`` (``publish: true``).
    ``LIVE`` — the listing is on Vinted (``vinted_id`` set).
    ``ENDED`` — the listing was taken down / sold and is no longer live.
    ``FAILED`` — the last push or publish failed (see ``last_error`` / ``schedule_error_*``).
    """

    LOCAL = "LOCAL"
    PENDING = "PENDING"
    VINTED_DRAFT = "VINTED_DRAFT"
    SCHEDULED = "SCHEDULED"
    LIVE = "LIVE"
    ENDED = "ENDED"
    FAILED = "FAILED"
