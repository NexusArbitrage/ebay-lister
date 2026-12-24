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
    SyncChangeKind,
    SyncChangeResolution,
    SyncRunStatus,
    SyncScope,
    SyncTrigger,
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


class EbayCategoryCondition(Base):
    """Persisted item-condition grades for one leaf category (Sell Metadata, write-through).

    eBay only accepts the grades a leaf category publishes, and it answers that list with one
    metered call per category. The process-local cache in :mod:`app.services.ebay.metadata` is
    just a fast path; this table is the record, so a restart (or the publish worker, which never
    opens the conditions dropdown) can still reconcile a product's condition with **no** network
    call. One row per grade; a fetch replaces the whole set for that
    ``(marketplace_id, category_id)`` and an empty answer writes nothing — "never fetched" and
    "eBay published nothing" stay different states, exactly like the in-process cache.
    """

    __tablename__ = "ebay_category_conditions"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    marketplace_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    category_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    condition_id: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    condition_code: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    label: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        sa.UniqueConstraint(
            "marketplace_id",
            "category_id",
            "condition_id",
            name="uq_ebay_category_conditions_marketplace_category_condition",
        ),
        sa.CheckConstraint(
            "condition_id > 0", name="ck_ebay_category_conditions_condition_id_positive"
        ),
        sa.Index("ix_ebay_category_conditions_category", "category_id"),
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
    #: Seller Hub content fields that no longer match eBay (title/description/aspects/…).
    #: Flag-only by default: sync never overwrites copy without an explicit pull.
    drift_fields: Mapped[list[str] | None] = mapped_column(sa.JSON)
    #: When the current drift was first detected (``None`` when the listing is in step).
    drift_detected_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: When eBay stopped answering for a still-published listing. Cleared if it reappears.
    missing_on_ebay_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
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


class InventorySyncRun(Base):
    """One inventory sync audit row — what was read, what changed and what it cost."""

    __tablename__ = "inventory_sync_runs"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    scope: Mapped[SyncScope] = mapped_column(
        enum_type(SyncScope, "ck_inventory_sync_runs_scope"),
        nullable=False,
        default=SyncScope.CATALOGUE,
        server_default=SyncScope.CATALOGUE.value,
    )
    triggered_by: Mapped[SyncTrigger] = mapped_column(
        enum_type(SyncTrigger, "ck_inventory_sync_runs_triggered_by"),
        nullable=False,
        default=SyncTrigger.MANUAL,
        server_default=SyncTrigger.MANUAL.value,
    )
    status: Mapped[SyncRunStatus] = mapped_column(
        enum_type(SyncRunStatus, "ck_inventory_sync_runs_status"),
        nullable=False,
        default=SyncRunStatus.RUNNING,
        server_default=SyncRunStatus.RUNNING.value,
    )
    marketplace_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    #: Set for a single-row run; ``requested_ids`` carries the selected ids.
    product_id: Mapped[int | None] = mapped_column(sa.Integer)
    requested_ids: Mapped[list[int] | None] = mapped_column(sa.JSON)
    products_scanned: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    products_updated: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    listings_updated: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    skipped: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    conflicts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    drift_detected: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    missing_listings: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    changes_recorded: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    ebay_calls: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    orders_error: Mapped[str | None] = mapped_column(sa.Text)
    errors: Mapped[list[str] | None] = mapped_column(sa.JSON)
    started_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    __table_args__ = (
        sa.Index("ix_inventory_sync_runs_started_at", "started_at"),
        sa.Index("ix_inventory_sync_runs_status", "status"),
    )


class ListingSyncChange(Base):
    """One Seller Hub difference for one listing, with the conflict-resolution audit trail."""

    __tablename__ = "listing_sync_changes"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    sync_run_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("inventory_sync_runs.id", ondelete="SET NULL"), nullable=True
    )
    product_id: Mapped[int] = mapped_column(
        sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    listing_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("product_listings.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[SyncChangeKind] = mapped_column(
        enum_type(SyncChangeKind, "ck_listing_sync_changes_kind"), nullable=False
    )
    #: The drifted field for CONTENT rows (``title``, ``description``, …), else ``None``.
    field: Mapped[str | None] = mapped_column(sa.String(64))
    #: The value eBay reported, and the local value it was compared against.
    ebay_value: Mapped[Any] = mapped_column(sa.JSON)
    local_value: Mapped[Any] = mapped_column(sa.JSON)
    resolution: Mapped[SyncChangeResolution] = mapped_column(
        enum_type(SyncChangeResolution, "ck_listing_sync_changes_resolution"),
        nullable=False,
        default=SyncChangeResolution.CONFLICT,
        server_default=SyncChangeResolution.CONFLICT.value,
    )
    message: Mapped[str | None] = mapped_column(sa.Text)
    resolved_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        sa.Index("ix_listing_sync_changes_product_resolution", "product_id", "resolution"),
        sa.Index("ix_listing_sync_changes_run", "sync_run_id"),
        sa.Index("ix_listing_sync_changes_kind", "kind"),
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
