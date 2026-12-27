"""Dispatch units: the warehouse side of a sale.

An eBay inventory sync can say *that* something sold (``quantity_sold``) but not *which order*
still has to leave the shelf. The orders feed knows the orders; this table turns each one into a
pick-list row: one :class:`DispatchUnit` per ``(order, SKU)`` pair, carrying the units to pull and
the moment they were picked.

Deliberate details:

* **One row per order and SKU.** eBay can split the same SKU over two line items of one order;
  both belong to the same physical pick, so the sync sums them into a single row keyed by
  ``(channel, ebay_order_id, sku_code)``.
* **Picked is a stamp, not a delete.** ``picked_at`` keeps the pack history and makes "mark
  picked" idempotent, and a later sync can never resurrect a unit the operator already pulled.
* **Three stamps make one stage (migration 0023).** ``picked_at`` → ``packed_at`` →
  ``dispatched_at``, each set once and never overwritten, always read in that order
  (:attr:`DispatchUnit.stage`). ``stage`` is **derived, never stored**, so the stamps stay the
  single source of truth. All three are the operator's: an eBay ``FULFILLED`` no longer writes
  ``dispatched_at`` (migration 0025) — it writes ``label_purchased_at``, because buying the
  postage and handing the parcel over are two different facts.
* **``sku_code`` is snapshotted.** The row survives even if the product's listing copy changes;
  it is only ever used for the order-level uniqueness key and for diagnostics.
* **``channel`` (migration 0020) is ``EBAY`` or ``VINTED``.** Phase 2A writes ``EBAY`` rows
  only; Phase 2B adds the Vinted source and the unified ``/api/v1/dispatch`` queue. The
  order-id column keeps its historical name ``ebay_order_id`` (the finances COGS join and the
  existing pick-list UI read it) and is also reachable as :attr:`DispatchUnit.order_ref`.
* **A label is orthogonal to the stage (migration 0025).** ``label_purchased_at`` says eBay
  reported the order ``FULFILLED``; ``buyer_name`` / ``buyer_postcode`` are the ``shipTo`` the
  same feed carried. None of the three is a stage stamp, and no operator tap clears the label.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship, synonym

from app.db.base import Base, utcnow

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.models.product import Product

#: The two sales channels a pick-list row can belong to (migration 0020).
DISPATCH_CHANNELS: tuple[str, ...] = ("EBAY", "VINTED")

#: The four stages a parcel moves through, in order. Derived from the stamps, never stored.
DISPATCH_STAGES: tuple[str, ...] = ("OPEN", "PICKED", "PACKED", "DISPATCHED")


class DispatchUnit(Base):
    """One ``(channel order, SKU)`` pair that has to be picked off the shelf."""

    __tablename__ = "dispatch_units"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(
        sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    #: The SKU as the order spelled it (trimmed) — the uniqueness key's third part.
    sku_code: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: ``EBAY`` or ``VINTED`` — the CHECK doubles as a typo guard.
    channel: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="EBAY", server_default="EBAY"
    )
    #: The marketplace's order id. The column keeps its historical name; ``order_ref`` is the
    #: channel-neutral synonym the Phase 2B dispatch queue reads.
    ebay_order_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    marketplace_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    #: Units of this SKU on this order (line items of the same SKU are already summed).
    quantity: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1)
    #: The marketplace's order creation date; the pick list ages rows by it.
    ordered_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: Set when the operator pulled the units; ``None`` means "still on the pick list".
    picked_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: Set when the parcel was boxed (migration 0023); never earlier than ``picked_at``.
    packed_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: Set when the parcel left — only ever by the operator. A feed ``FULFILLED`` no longer
    #: writes this: buying the postage is not the same as handing the parcel over.
    dispatched_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: Set when eBay reported the order/line ``FULFILLED`` — a label exists (migration 0025).
    #: Never cleared by a tap, because it is a marketplace fact rather than an operator stamp.
    label_purchased_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: What the feed said about the shipment; both stay ``None`` until eBay reports one.
    carrier_name: Mapped[str | None] = mapped_column(sa.String(64))
    tracking_code: Mapped[str | None] = mapped_column(sa.String(128))
    #: The ``shipTo`` the orders feed already carried (migration 0025) — what the printed
    #: Pick & Pack sheet puts on the parcel. ``None`` until a feed or mirror names one.
    buyer_name: Mapped[str | None] = mapped_column(sa.String(128))
    buyer_postcode: Mapped[str | None] = mapped_column(sa.String(16))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    #: Channel-neutral alias of :attr:`ebay_order_id` (one attribute, no second column).
    order_ref = synonym("ebay_order_id")

    product: Mapped[Product] = relationship(back_populates="dispatch_units")

    @property
    def stage(self) -> str:
        """Where the parcel has got to: ``OPEN`` → ``PICKED`` → ``PACKED`` → ``DISPATCHED``.

        Derived from the stamps in that precedence order, so a row is in exactly one stage and
        no stamp combination can leave it between two of them.
        """
        if self.dispatched_at is not None:
            return "DISPATCHED"
        if self.packed_at is not None:
            return "PACKED"
        if self.picked_at is not None:
            return "PICKED"
        return "OPEN"

    __table_args__ = (
        sa.UniqueConstraint(
            "channel",
            "ebay_order_id",
            "sku_code",
            name="uq_dispatch_units_channel_order_sku",
        ),
        sa.CheckConstraint(
            "channel IN ('EBAY', 'VINTED')", name="ck_dispatch_units_channel"
        ),
        sa.CheckConstraint("quantity >= 1", name="ck_dispatch_units_quantity_positive"),
        sa.Index("ix_dispatch_units_product", "product_id"),
        #: The pick list only ever reads the unpicked rows.
        sa.Index("ix_dispatch_units_picked_at", "picked_at"),
        #: The per-channel open pick list (migration 0020).
        sa.Index("ix_dispatch_units_channel_picked", "channel", "picked_at"),
        #: The queue's stage filter and the "what is still not sent" default (migration 0023).
        sa.Index("ix_dispatch_units_channel_dispatched", "channel", "dispatched_at"),
    )


__all__ = ["DISPATCH_CHANNELS", "DISPATCH_STAGES", "DispatchUnit"]
