"""Photos: the raw material of the pipeline, grouped by QR label boundaries."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow
from app.db.enums import CapturedAtSource, PhotoStatus, enum_type

if TYPE_CHECKING:
    from app.models.product import Product


class Photo(Base):
    """One ingested image.

    ``qr_code`` is only set on the *boundary* shot (the label photo the owner shoots
    first for each item — plan D18, label-first workflow). Non-boundary photos inherit
    their product from the preceding boundary shot.
    """

    __tablename__ = "photos"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    product_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=True
    )
    status: Mapped[PhotoStatus] = mapped_column(
        enum_type(PhotoStatus, "ck_photos_status"),
        nullable=False,
        default=PhotoStatus.INGESTED,
        server_default=PhotoStatus.INGESTED.value,
    )

    # --- Files ------------------------------------------------------------
    original_path: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    stored_path: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    thumbnail_path: Mapped[str | None] = mapped_column(sa.String(512))
    filename: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    width: Mapped[int | None] = mapped_column(sa.Integer)
    height: Mapped[int | None] = mapped_column(sa.Integer)

    # --- Capture metadata -------------------------------------------------
    captured_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    captured_at_source: Mapped[CapturedAtSource | None] = mapped_column(
        enum_type(CapturedAtSource, "ck_photos_captured_at_source"), nullable=True
    )

    # --- Ordering / grouping ---------------------------------------------
    sort_index: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    is_primary: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("0")
    )
    qr_code: Mapped[str | None] = mapped_column(sa.String(64))
    is_qr_boundary: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("0")
    )

    # --- Image hosting (Step 6) ------------------------------------------
    r2_key: Mapped[str | None] = mapped_column(sa.String(512))
    r2_url: Mapped[str | None] = mapped_column(sa.String(1024))
    r2_uploaded_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    #: Bumped whenever the processed pixels are rewritten (rotate/crop). Part of the media
    #: cache-buster, the R2 object key and the AI input hash.
    revision: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )

    ingested_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    product: Mapped[Product | None] = relationship(back_populates="photos")

    __table_args__ = (
        sa.UniqueConstraint("stored_path", name="uq_photos_stored_path"),
        sa.UniqueConstraint("sha256", name="uq_photos_sha256"),
        sa.CheckConstraint("file_size_bytes >= 0", name="ck_photos_file_size_non_negative"),
        sa.CheckConstraint("sort_index >= 0", name="ck_photos_sort_index_non_negative"),
        sa.CheckConstraint("revision >= 0", name="ck_photos_revision_non_negative"),
        sa.Index("ix_photos_product_sort", "product_id", "sort_index"),
        sa.Index("ix_photos_status", "status"),
        sa.Index("ix_photos_qr_code", "qr_code"),
        sa.Index("ix_photos_ingested_at", "ingested_at"),
    )
