"""eBay mirrors: policies, taxonomy cache, listings and inbound webhook events."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow
from app.db.enums import (
    AdStatus,
    AspectCardinality,
    AspectMode,
    EbayPolicyType,
    ListingFormat,
    NotificationProcessStatus,
    OfferStatus,
    enum_type,
)

if TYPE_CHECKING:
    from app.models.product import Product


class EbayPolicy(Base):
    """Cached fulfillment/payment/return policies (one ``getPolicies`` call per type)."""

    __tablename__ = "ebay_policies"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    policy_type: Mapped[EbayPolicyType] = mapped_column(
        enum_type(EbayPolicyType, "ck_ebay_policies_policy_type"), nullable=False
    )
    ebay_policy_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    marketplace_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    name: Mapped[str | None] = mapped_column(sa.String(255))
    description: Mapped[str | None] = mapped_column(sa.Text)
    is_default: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("0")
    )
    raw: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    fetched_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        sa.UniqueConstraint(
            "policy_type",
            "ebay_policy_id",
            "marketplace_id",
            name="uq_ebay_policies_type_policy_marketplace",
        ),
        sa.Index("ix_ebay_policies_marketplace", "marketplace_id"),
    )


class EbayCategory(Base):
    """Flattened category tree (one ``getCategoryTree`` call, then local search)."""

    __tablename__ = "ebay_categories"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    category_tree_id: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    category_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    parent_category_id: Mapped[str | None] = mapped_column(sa.String(32))
    full_path: Mapped[str | None] = mapped_column(sa.String(1024))
    is_leaf: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=True, server_default=sa.text("1")
    )
    marketplace_id: Mapped[str | None] = mapped_column(sa.String(32))
    fetched_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        sa.UniqueConstraint(
            "category_tree_id", "category_id", name="uq_ebay_categories_tree_category"
        ),
        sa.Index("ix_ebay_categories_name", "name"),
        sa.Index("ix_ebay_categories_parent", "parent_category_id"),
    )


class EbayCategorySuggestion(Base):
    """Cached ``getCategorySuggestions`` answer for one title query (Session B).

    One row per ``(category_tree_id, query_key)`` where ``query_key`` is the normalised,
    lower-cased query text. ``payload`` is the parsed suggestion list (category ids, names,
    ancestors, relevancy) so resolving a cached answer needs no network call; ``fetched_at``
    is what the ``EBAY_CATEGORY_SUGGESTION_TTL_DAYS`` expiry is measured against.
    """

    __tablename__ = "ebay_category_suggestions"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    marketplace_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    category_tree_id: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    query_key: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON, nullable=False, default=dict, server_default=sa.text("'{}'")
    )
    fetched_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, server_default=sa.text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        sa.UniqueConstraint(
            "category_tree_id",
            "query_key",
            name="uq_ebay_category_suggestions_tree_query",
        ),
        sa.Index("ix_ebay_category_suggestions_fetched_at", "fetched_at"),
    )


class EbayCategoryAspect(Base):
    """Cached item aspects for a single category (fetched on demand, never prefetched)."""

    __tablename__ = "ebay_category_aspects"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    category_tree_id: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    category_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    aspect_name: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    is_required: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("0")
    )
    aspect_mode: Mapped[AspectMode | None] = mapped_column(
        enum_type(AspectMode, "ck_ebay_category_aspects_aspect_mode"), nullable=True
    )
    cardinality: Mapped[AspectCardinality | None] = mapped_column(
        enum_type(AspectCardinality, "ck_ebay_category_aspects_cardinality"), nullable=True
    )
    data_type: Mapped[str | None] = mapped_column(sa.String(32))
    allowed_values: Mapped[list[str] | None] = mapped_column(sa.JSON)
    fetched_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        sa.UniqueConstraint(
            "category_id", "aspect_name", name="uq_ebay_category_aspects_category_aspect"
        ),
        sa.Index("ix_ebay_category_aspects_category", "category_id"),
    )


class ProductListing(Base):
    """Per-marketplace listing state (Phase 2: fed by webhooks, not by polling)."""

    __tablename__ = "product_listings"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(
        sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    marketplace_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    ebay_offer_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    ebay_listing_id: Mapped[str | None] = mapped_column(sa.String(64))
    offer_status: Mapped[OfferStatus] = mapped_column(
        enum_type(OfferStatus, "ck_product_listings_offer_status"),
        nullable=False,
        default=OfferStatus.CREATED,
        server_default=OfferStatus.CREATED.value,
    )
    listing_format: Mapped[ListingFormat] = mapped_column(
        enum_type(ListingFormat, "ck_product_listings_listing_format"),
        nullable=False,
        default=ListingFormat.FIXED_PRICE,
        server_default=ListingFormat.FIXED_PRICE.value,
    )
    quantity: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=1, server_default=sa.text("1")
    )
    quantity_sold: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    price_cents: Mapped[int | None] = mapped_column(sa.Integer)
    currency: Mapped[str] = mapped_column(
        sa.String(3), nullable=False, default="GBP", server_default="GBP"
    )
    #: Promoted Listings Standard ad state (P6). ``ad_id`` / ``ad_status`` are ``NULL`` until
    #: an ad is created (or read back from eBay); ``ad_rate_pct`` is the bid percentage eBay
    #: last confirmed — never an assumption.
    ad_id: Mapped[str | None] = mapped_column(sa.String(64))
    ad_rate_pct: Mapped[float | None] = mapped_column(sa.Float)
    ad_status: Mapped[AdStatus | None] = mapped_column(
        enum_type(AdStatus, "ck_product_listings_ad_status"), nullable=True
    )
    listed_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    sold_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    last_notification_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: When inventory sync last refreshed this row from eBay (the drawer's "as of" stamp).
    last_synced_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: Why the last refresh of *this* row could not complete (the run itself keeps going).
    last_sync_error: Mapped[str | None] = mapped_column(sa.Text)
    raw: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    product: Mapped[Product] = relationship(back_populates="listings")

    __table_args__ = (
        sa.UniqueConstraint(
            "marketplace_id", "ebay_offer_id", name="uq_product_listings_marketplace_offer"
        ),
        sa.CheckConstraint("quantity >= 0", name="ck_product_listings_quantity_non_negative"),
        sa.CheckConstraint(
            "quantity_sold >= 0", name="ck_product_listings_quantity_sold_non_negative"
        ),
        sa.CheckConstraint(
            "price_cents IS NULL OR price_cents >= 0",
            name="ck_product_listings_price_cents_non_negative",
        ),
        sa.Index("ix_product_listings_product", "product_id"),
        sa.Index("ix_product_listings_ebay_listing_id", "ebay_listing_id"),
        #: The inventory list filters on this column (live / ended / sold).
        sa.Index("ix_product_listings_offer_status", "offer_status"),
    )


class EbayNotification(Base):
    """Raw inbound eBay notification (Phase 2).

    The table exists in Phase 1 so that Phase 2 webhooks are pure data writes: the
    endpoint inserts a row and a processor flips ``process_status`` — no schema change
    required to switch on the receiver.
    """

    __tablename__ = "ebay_notifications"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    notification_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    topic: Mapped[str | None] = mapped_column(sa.String(128))
    event_date: Mapped[datetime | None] = mapped_column(sa.DateTime)
    signature_valid: Mapped[bool | None] = mapped_column(sa.Boolean)
    payload: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON, nullable=False, default=dict, server_default=sa.text("'{}'")
    )
    received_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    process_status: Mapped[NotificationProcessStatus] = mapped_column(
        enum_type(NotificationProcessStatus, "ck_ebay_notifications_process_status"),
        nullable=False,
        default=NotificationProcessStatus.PENDING,
        server_default=NotificationProcessStatus.PENDING.value,
    )
    processed_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    error: Mapped[str | None] = mapped_column(sa.Text)

    # Resolution hints: the webhook payload only carries eBay identifiers.
    product_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("products.id", ondelete="SET NULL"), nullable=True
    )
    related_sku: Mapped[str | None] = mapped_column(sa.String(64))
    related_listing_id: Mapped[str | None] = mapped_column(sa.String(64))

    product: Mapped[Product | None] = relationship(back_populates="notifications")

    __table_args__ = (
        sa.UniqueConstraint("notification_id", name="uq_ebay_notifications_notification_id"),
        sa.Index("ix_ebay_notifications_status_received", "process_status", "received_at"),
        sa.Index("ix_ebay_notifications_listing_id", "related_listing_id"),
    )
