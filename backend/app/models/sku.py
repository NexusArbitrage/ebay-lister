"""SKU issuance: the counter, the printed batches and the individual SKU codes."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow
from app.db.enums import SkuStatus, enum_type

if TYPE_CHECKING:
    from app.models.product import Product


class SkuSequence(Base):
    """Atomic per-prefix counter.

    Incremented with ``UPDATE ... RETURNING`` so two concurrent label generations can
    never hand out the same code (see plan D4).
    """

    __tablename__ = "sku_sequences"

    prefix: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    separator: Mapped[str] = mapped_column(
        sa.String(4), nullable=False, default="-", server_default=sa.text("'-'")
    )
    padding: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=4, server_default=sa.text("4")
    )
    next_number: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=1, server_default=sa.text("1")
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        sa.CheckConstraint("next_number >= 1", name="ck_sku_sequences_next_number_positive"),
        sa.CheckConstraint("padding >= 1 AND padding <= 10", name="ck_sku_sequences_padding_range"),
    )


class SkuBatch(Base):
    """One printed label sheet: which SKUs were generated, and with which layout."""

    __tablename__ = "sku_batches"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    label: Mapped[str | None] = mapped_column(sa.String(120))
    prefix: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    separator: Mapped[str] = mapped_column(
        sa.String(4), nullable=False, default="-", server_default=sa.text("'-'")
    )
    start_number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    padding: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=4, server_default=sa.text("4")
    )
    layout: Mapped[str] = mapped_column(
        sa.String(32), nullable=False, default="avery_5160", server_default="avery_5160"
    )
    qr_size_mm: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=25, server_default=sa.text("25")
    )
    include_text: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=True, server_default=sa.text("1")
    )
    pdf_path: Mapped[str | None] = mapped_column(sa.String(255))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    skus: Mapped[list[Sku]] = relationship(back_populates="batch")

    __table_args__ = (
        sa.CheckConstraint("count > 0 AND count <= 500", name="ck_sku_batches_count_range"),
        sa.CheckConstraint("start_number >= 1", name="ck_sku_batches_start_number_positive"),
        sa.Index("ix_sku_batches_created_at", "created_at"),
    )


class Sku(Base):
    """A physical, printable SKU code (one label, one QR code)."""

    __tablename__ = "skus"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    code: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    prefix: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    sequence_number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    batch_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("sku_batches.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[SkuStatus] = mapped_column(
        enum_type(SkuStatus, "ck_skus_status"),
        nullable=False,
        default=SkuStatus.GENERATED,
        server_default=SkuStatus.GENERATED.value,
    )
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    assigned_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    voided_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    batch: Mapped[SkuBatch | None] = relationship(back_populates="skus")
    product: Mapped[Product | None] = relationship(back_populates="sku")

    __table_args__ = (
        sa.UniqueConstraint("code", name="uq_skus_code"),
        sa.UniqueConstraint("prefix", "sequence_number", name="uq_skus_prefix_sequence_number"),
        sa.CheckConstraint("sequence_number >= 1", name="ck_skus_sequence_number_positive"),
        sa.Index("ix_skus_status", "status"),
    )
