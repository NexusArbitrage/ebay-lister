"""The product: one sellable item, owning the eBay listing fields and its history."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow
from app.db.enums import ProductStatus, StatusActor, VintedVatTreatment, enum_type

if TYPE_CHECKING:
    from app.models.ai import AiGeneration
    from app.models.dispatch import DispatchUnit
    from app.models.ebay import EbayNotification, ProductListing
    from app.models.photo import Photo
    from app.models.publish import PublishItem
    from app.models.sku import Sku


class Product(Base):
    """A single item moving through draft → approved → published → sold."""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    sku_id: Mapped[int] = mapped_column(
        sa.ForeignKey("skus.id", ondelete="RESTRICT"), nullable=False
    )
    sku_code: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    status: Mapped[ProductStatus] = mapped_column(
        enum_type(ProductStatus, "ck_products_status"),
        nullable=False,
        default=ProductStatus.DRAFT,
        server_default=ProductStatus.DRAFT.value,
    )

    # --- Listing copy (AI draft, human edited) ---------------------------
    title: Mapped[str | None] = mapped_column(sa.Text)
    description: Mapped[str | None] = mapped_column(sa.Text)
    brand: Mapped[str | None] = mapped_column(sa.String(120))
    #: Manufacturer part / model number (``774920``). Optional, typed in by the owner,
    #: and appended verbatim to the bottom of the description when
    #: ``listing.seo_rules.append_bare_product_code`` is set.
    product_code: Mapped[str | None] = mapped_column(sa.Text)

    # --- eBay taxonomy ---------------------------------------------------
    category_id: Mapped[str | None] = mapped_column(sa.String(32))
    category_name: Mapped[str | None] = mapped_column(sa.String(255))
    category_path: Mapped[str | None] = mapped_column(sa.String(512))
    #: Who picked ``category_id``: ``"manual"`` (a human edit) or ``"ai"`` (grounded via eBay
    #: Taxonomy suggestions). ``NULL`` on pre-0010 rows and is treated as manual: only an
    #: empty category, or a ``force`` re-roll of an ``"ai"`` category, is auto-assigned.
    category_source: Mapped[str | None] = mapped_column(sa.String(16))
    #: The 3–5 runner-up suggestions from the last grounding run, shaped
    #: ``{category_id, category_name, category_path, relevancy, selectable, source}``.
    category_candidates: Mapped[list[dict[str, Any]] | None] = mapped_column(sa.JSON)
    item_specifics: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON, nullable=False, default=dict, server_default=sa.text("'{}'")
    )

    # --- Condition / pricing ---------------------------------------------
    condition_code: Mapped[str | None] = mapped_column(sa.String(64))
    condition_description: Mapped[str | None] = mapped_column(sa.Text)
    price_cents: Mapped[int | None] = mapped_column(sa.Integer)
    #: What the item cost to acquire (COGS), in the same minor unit as ``price_cents``.
    #: Local-only and nullable on purpose: ``NULL`` is "not known yet", and no total may read
    #: it as £0.00 (see ``app.services.pricing``).
    cost_cents: Mapped[int | None] = mapped_column(sa.Integer)
    #: The owner's outbound postage *cost* estimate. ``NULL`` inherits the parcel class's
    #: ``cost_cents`` from ``app_settings['pricing.margin_defaults']``.
    postage_cost_cents: Mapped[int | None] = mapped_column(sa.Integer)
    #: Promoted Listings Standard ad rate override, as a percentage (e.g. ``5.0``).
    #: ``NULL`` inherits the account default (``pricing.margin_defaults.ad_rate_percent``),
    #: ``0`` is an explicit opt-out (no ad, no ad fee) and ``2.0..100.0`` promotes at that rate.
    ad_rate_pct: Mapped[float | None] = mapped_column(sa.Float)
    #: VAT treatment printed on a Vinted invoice when this product is the linked item
    #: (migration 0019): ``STANDARD`` / ``ZERO`` or ``NULL`` = inherit (zero-rated catalog
    #: ids, then standard). Local only — never sent to eBay — and editable in any status.
    vat_treatment: Mapped[VintedVatTreatment | None] = mapped_column(
        enum_type(VintedVatTreatment, "ck_products_vat_treatment"), nullable=True
    )
    currency: Mapped[str] = mapped_column(
        sa.String(3), nullable=False, default="GBP", server_default="GBP"
    )
    quantity: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=1, server_default=sa.text("1")
    )

    # --- Physical storage ------------------------------------------------
    #: Optional bin/shelf label. Editable before *and* after publish.
    storage_bin: Mapped[str | None] = mapped_column(sa.String(64))

    # --- Postage (P3 overrides) ------------------------------------------
    #: Parcel class from ``app_settings['ebay.postage_presets']`` (``small_parcel``, …).
    #: Blank inherits ``ebay.default_policies['fulfillment']``, which is what every row did
    #: before the presets existed — so a NULL here is "unchanged", never "no postage".
    postage_preset: Mapped[str | None] = mapped_column(sa.String(64))
    #: Escape hatch for the one-off policy the presets do not cover. Beats the preset; both
    #: blank means the item ships under the account default.
    fulfillment_policy_id: Mapped[str | None] = mapped_column(sa.String(64))

    # --- eBay identifiers (mirrored for fast lookups) --------------------
    ebay_offer_id: Mapped[str | None] = mapped_column(sa.String(64))
    ebay_listing_id: Mapped[str | None] = mapped_column(sa.String(64))
    ebay_marketplace_id: Mapped[str | None] = mapped_column(sa.String(32))

    # --- Stock refresh (P7: stale stock end & recreate) -------------------
    #: When the listing was last withdrawn and republished on eBay — Day-0 of the stale clock
    #: (``COALESCE(refreshed_at, published_at)``). ``NULL`` until the first refresh.
    refreshed_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: How many successful refreshes this listing has had (migration 0012, default ``0``).
    refresh_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    #: The ``listingId`` the most recent refresh withdrew, kept so the dead listing stays
    #: traceable after ``ebay_listing_id`` moves to the replacement.
    previous_listing_id: Mapped[str | None] = mapped_column(sa.String(64))

    # --- Lifecycle timestamps --------------------------------------------
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    sold_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    last_ebay_sync_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    ai_generated_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    archived_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    notes: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    sku: Mapped[Sku] = relationship(back_populates="product")
    photos: Mapped[list[Photo]] = relationship(
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="Photo.sort_index",
    )
    ai_generations: Mapped[list[AiGeneration]] = relationship(
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="AiGeneration.created_at",
    )
    status_history: Mapped[list[ProductStatusHistory]] = relationship(
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="ProductStatusHistory.created_at",
    )
    listings: Mapped[list[ProductListing]] = relationship(
        back_populates="product", cascade="all, delete-orphan"
    )
    publish_items: Mapped[list[PublishItem]] = relationship(back_populates="product")
    notifications: Mapped[list[EbayNotification]] = relationship(back_populates="product")
    dispatch_units: Mapped[list[DispatchUnit]] = relationship(
        back_populates="product", cascade="all, delete-orphan"
    )

    __table_args__ = (
        sa.UniqueConstraint("sku_id", name="uq_products_sku_id"),
        sa.UniqueConstraint("sku_code", name="uq_products_sku_code"),
        sa.CheckConstraint(
            "price_cents IS NULL OR price_cents >= 0",
            name="ck_products_price_cents_non_negative",
        ),
        #: A cost is money too: a negative COGS is a typo, and a stored negative would inflate
        #: every margin report. ``NULL`` stays legal — that is "unknown".
        sa.CheckConstraint(
            "cost_cents IS NULL OR cost_cents >= 0",
            name="ck_products_cost_cents_non_negative",
        ),
        sa.CheckConstraint(
            "postage_cost_cents IS NULL OR postage_cost_cents >= 0",
            name="ck_products_postage_cost_cents_non_negative",
        ),
        #: An ad rate is a percentage of the sale: negative or above 100 would break every margin.
        sa.CheckConstraint(
            "ad_rate_pct IS NULL OR (ad_rate_pct >= 0 AND ad_rate_pct <= 100)",
            name="ck_products_ad_rate_pct_range",
        ),
        #: Sold-out is a storable state (0), not an invalid one: eBay reports a depleted
        #: inventory item and the inventory tab must be able to record it. "Never publish a
        #: zero-quantity listing" is a mapper rule (``max(1, …)``), not a storage rule.
        sa.CheckConstraint("quantity >= 0", name="ck_products_quantity_non_negative"),
        sa.Index("ix_products_status", "status"),
        sa.Index("ix_products_storage_bin", "storage_bin"),
        sa.Index("ix_products_ebay_offer_id", "ebay_offer_id"),
        sa.Index("ix_products_ebay_listing_id", "ebay_listing_id"),
        sa.Index("ix_products_created_at", "created_at"),
    )


class ProductStatusHistory(Base):
    """Append-only audit trail of every status transition."""

    __tablename__ = "product_status_history"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(
        sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    from_status: Mapped[ProductStatus | None] = mapped_column(
        enum_type(ProductStatus, "ck_product_status_history_from_status"), nullable=True
    )
    to_status: Mapped[ProductStatus] = mapped_column(
        enum_type(ProductStatus, "ck_product_status_history_to_status"), nullable=False
    )
    reason: Mapped[str | None] = mapped_column(sa.String(255))
    actor: Mapped[StatusActor] = mapped_column(
        enum_type(StatusActor, "ck_product_status_history_actor"),
        nullable=False,
        default=StatusActor.SYSTEM,
        server_default=StatusActor.SYSTEM.value,
    )
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    product: Mapped[Product] = relationship(back_populates="status_history")

    __table_args__ = (
        sa.Index("ix_product_status_history_product_created", "product_id", "created_at"),
    )
