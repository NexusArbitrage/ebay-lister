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
    INGESTED = "INGESTED"
    PROCESSED = "PROCESSED"
    UNASSIGNED = "UNASSIGNED"
    SKIPPED = "SKIPPED"


class CapturedAtSource(enum.StrEnum):
    EXIF = "EXIF"
    FILE_MTIME = "FILE_MTIME"
    MANUAL = "MANUAL"
    INGEST_TIME = "INGEST_TIME"


class IngestionTrigger(enum.StrEnum):
    WATCHER = "WATCHER"
    MANUAL = "MANUAL"
    CLI = "CLI"


class IngestionStatus(enum.StrEnum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_ERRORS = "COMPLETED_WITH_ERRORS"
    FAILED = "FAILED"


class AiGenerationStatus(enum.StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    VALIDATION_FAILED = "VALIDATION_FAILED"


class AiTrigger(enum.StrEnum):
    PIPELINE = "PIPELINE"
    MANUAL = "MANUAL"
    RETRY = "RETRY"


class PublishRunMode(enum.StrEnum):
    DRAFT = "DRAFT"
    LIVE = "LIVE"


class PublishRunStatus(enum.StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_ERRORS = "COMPLETED_WITH_ERRORS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class PublishStage(enum.StrEnum):
    OFFER = "OFFER"
    PUBLISH = "PUBLISH"


class PublishItemStatus(enum.StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class EbayPolicyType(enum.StrEnum):
    FULFILLMENT = "FULFILLMENT"
    PAYMENT = "PAYMENT"
    RETURN = "RETURN"


class OfferStatus(enum.StrEnum):
    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"
    ENDED = "ENDED"
    OUT_OF_STOCK = "OUT_OF_STOCK"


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
