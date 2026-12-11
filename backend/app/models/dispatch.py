"""Dispatch units: the warehouse side of a sale.

An eBay inventory sync can say *that* something sold (``quantity_sold``) but not *which order*
still has to leave the shelf. The orders feed knows the orders; this table turns each one into a
pick-list row: one :class:`DispatchUnit` per ``(order, SKU)`` pair, carrying the units to pull and
the moment they were picked.

Deliberate details:

* **One row per order and SKU.** eBay can split the same SKU over two line items of one order;
  both belong to the same physical pick, so the sync sums them into a single row keyed by
  ``(ebay_order_id, sku_code)``.
* **Picked is a stamp, not a delete.** ``picked_at`` keeps the pack history and makes "mark
  picked" idempotent, and a later sync can never resurrect a unit the operator already pulled.
* **``sku_code`` is snapshotted.** The row survives even if the product's listing copy changes;
  it is only ever used for the order-level uniqueness key and for diagnostics.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.models.product import Product


class DispatchUnit(Base):
    """One ``(eBay order, SKU)`` pair that has to be picked off the shelf."""

    __tablename__ = "dispatch_units"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(
        sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    #: The SKU as the order spelled it (trimmed) — the uniqueness key's second half.
    sku_code: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    ebay_order_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    marketplace_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    #: Units of this SKU on this order (line items of the same SKU are already summed).
    quantity: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1)
    #: eBay's ``creationDate`` for the order; the pick list ages rows by it.
    ordered_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: Set when the operator pulled the units; ``None`` means "still on the pick list".
    picked_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    product: Mapped[Product] = relationship(back_populates="dispatch_units")

    __table_args__ = (
        sa.UniqueConstraint(
            "ebay_order_id", "sku_code", name="uq_dispatch_units_order_sku"
        ),
        sa.CheckConstraint("quantity >= 1", name="ck_dispatch_units_quantity_positive"),
        sa.Index("ix_dispatch_units_product", "product_id"),
        #: The pick list only ever reads the unpicked rows.
        sa.Index("ix_dispatch_units_picked_at", "picked_at"),
    )


__all__ = ["DispatchUnit"]
