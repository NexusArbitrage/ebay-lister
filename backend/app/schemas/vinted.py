"""Vinted (via Dotb) schemas — the read-only mirror views and the sync/webhook payloads.

Money is integer cents in the order's own ``currency`` (``payout_cents`` may be negative);
timestamps are UTC and serialise with an explicit offset (``UtcDatetime``). Phase 1A is
read-only: there is no request schema for any write to Vinted.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.enums import VintedEventStatus, VintedOrderLifecycle
from app.schemas.common import UtcDatetime

SyncRunStatus = Literal["RUNNING", "COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED"]
SyncTrigger = Literal["MANUAL", "WORKER"]


class VintedAccountRead(BaseModel):
    """One mirrored Vinted account (``GET /accounts``)."""

    model_config = ConfigDict(from_attributes=True)

    dotb_account_id: str
    login: str | None = None
    vinted_id: int | None = None
    country: str | None = None
    channel: str | None = None
    desktop_connected: bool | None = None
    desktop_last_seen_at: UtcDatetime | None = None
    bridge_connected: bool | None = None
    bridge_last_seen_at: UtcDatetime | None = None
    token_scopes: str | None = None
    first_seen_at: UtcDatetime
    last_synced_at: UtcDatetime


class VintedOrderRead(BaseModel):
    """One mirrored Vinted order with its derived money-cycle state."""

    model_config = ConfigDict(from_attributes=True)

    dotb_order_id: str
    account_login: str | None = None
    buyer_login: str | None = None
    buyer_name: str | None = None
    buyer_country_code: str | None = None
    customer_id: str | None = None
    title: str | None = None
    status: str | None = None
    normalized_status: str | None = None
    transaction_user_status: str | None = None
    lifecycle_state: VintedOrderLifecycle
    order_date: UtcDatetime | None = None
    status_updated_at: UtcDatetime | None = None
    shipping_deadline_date: UtcDatetime | None = None
    ready_for_pickup_at: UtcDatetime | None = None
    delivered_at: UtcDatetime | None = None
    estimated_clear_at: UtcDatetime | None = None
    cleared_at: UtcDatetime | None = None
    refunded_at: UtcDatetime | None = None
    cancelled_at: UtcDatetime | None = None
    withdrawn_at: UtcDatetime | None = None
    currency: str | None = None
    original_price_cents: int | None = None
    subtotal_cents: int | None = None
    subtotal_vat_cents: int | None = None
    shipping_cents: int | None = None
    shipping_vat_cents: int | None = None
    service_fee_cents: int | None = None
    vat_rate: str | None = None
    payout_cents: int | None = None
    gross_profit_cents: int | None = None
    total_cost_cents: int | None = None
    item_count: int = 0
    dotb_invoice_id: str | None = None
    vinted_order_uuid: str | None = None
    vinted_transaction_id: int | None = None
    vinted_conversation_uuid: str | None = None
    vinted_conversation_id: int | None = None
    carrier_name: str | None = None
    tracking_code: str | None = None
    tracking_url: str | None = None
    shipping_label_url: str | None = None
    note: str | None = None
    ship_name: str | None = None
    ship_line1: str | None = None
    ship_line2: str | None = None
    ship_city: str | None = None
    ship_postal_code: str | None = None
    ship_country_code: str | None = None
    first_seen_at: UtcDatetime
    last_synced_at: UtcDatetime


class VintedOrderItemRead(BaseModel):
    """One line item of a mirrored order, linked to the local product by SKU."""

    model_config = ConfigDict(from_attributes=True)

    dotb_order_item_id: str
    vinted_item_id: str | None = None
    vinted_id: int | None = None
    title: str | None = None
    catalog_id: int | None = None
    sku: str | None = None
    product_id: int | None = None
    location: str | None = None
    thumbnail_url: str | None = None
    supplier_link: str | None = None
    original_price_cents: int | None = None
    selling_price_cents: int | None = None
    purchase_price_cents: int | None = None
    currency: str | None = None
    first_seen_at: UtcDatetime
    last_synced_at: UtcDatetime


class VintedEventRead(BaseModel):
    """One mirrored Dotb event (polled or delivered by webhook)."""

    model_config = ConfigDict(from_attributes=True)

    event_id: str
    source: str
    event_type: str
    dotb_order_id: str | None = None
    created_at: UtcDatetime | None = None
    received_at: UtcDatetime
    status: VintedEventStatus
    attempts: int = 0
    processed_at: UtcDatetime | None = None
    error: str | None = None


class VintedSyncRunRead(BaseModel):
    """One sync run: window, counts, Dotb calls and errors."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    trigger: SyncTrigger
    status: SyncRunStatus
    window_start: UtcDatetime | None = None
    window_end: UtcDatetime | None = None
    accounts_synced: int = 0
    orders_fetched: int = 0
    orders_created: int = 0
    orders_upserted: int = 0
    items_upserted: int = 0
    items_removed: int = 0
    products_linked: int = 0
    events_fetched: int = 0
    events_processed: int = 0
    events_ignored: int = 0
    events_failed: int = 0
    orders_cleared: int = 0
    dotb_calls: int = 0
    errors: list[str] = Field(default_factory=list)
    started_at: UtcDatetime
    finished_at: UtcDatetime | None = None

    @field_validator("errors", mode="before")
    @classmethod
    def _none_errors_to_empty(cls, value: object) -> object:
        """A clean run stores SQL ``NULL`` in ``vinted_sync_runs.errors`` — render ``[]``."""
        return [] if value is None else value


class VintedAccountListResponse(BaseModel):
    """``GET /vinted/accounts``."""

    items: list[VintedAccountRead] = Field(default_factory=list)


class VintedOrderListResponse(BaseModel):
    """``GET /vinted/orders`` — one page plus the total matching the filters."""

    items: list[VintedOrderRead] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class VintedOrderDetailResponse(BaseModel):
    """``GET /vinted/orders/{dotb_order_id}`` — the order, its items and its events."""

    order: VintedOrderRead
    items: list[VintedOrderItemRead] = Field(default_factory=list)
    events: list[VintedEventRead] = Field(default_factory=list)


class VintedEventListResponse(BaseModel):
    """``GET /vinted/events`` — one page plus the total matching the filters."""

    items: list[VintedEventRead] = Field(default_factory=list)
    total: int = 0
    limit: int = 100
    offset: int = 0


class VintedSyncStatusResponse(BaseModel):
    """``GET /vinted/sync/status`` — configuration, counts and the last run (0 Dotb calls)."""

    configured: bool
    webhook_configured: bool
    write_enabled: bool
    direct_publish_enabled: bool
    base_url: str
    scopes: list[str] = Field(default_factory=list)
    accounts: int = 0
    orders: int = 0
    by_lifecycle: dict[str, int] = Field(default_factory=dict)
    events: int = 0
    events_pending: int = 0
    last_run: VintedSyncRunRead | None = None


class VintedSyncRequest(BaseModel):
    """Body for ``POST /vinted/sync`` — optional lookback override (default 60 days)."""

    model_config = ConfigDict(extra="forbid")

    lookback_days: int | None = Field(default=None, ge=1, le=365)


class VintedSyncResponse(BaseModel):
    """``POST /vinted/sync`` — what the run did and how many Dotb calls it spent."""

    run_id: int | None = None
    trigger: SyncTrigger
    status: SyncRunStatus
    window_start: UtcDatetime | None = None
    window_end: UtcDatetime | None = None
    dotb_calls: int = 0
    accounts_synced: int = 0
    orders_fetched: int = 0
    orders_created: int = 0
    orders_upserted: int = 0
    items_upserted: int = 0
    items_removed: int = 0
    products_linked: int = 0
    events_fetched: int = 0
    events_processed: int = 0
    events_ignored: int = 0
    events_failed: int = 0
    orders_cleared: int = 0
    errors: list[str] = Field(default_factory=list)
    started_at: UtcDatetime | None = None
    finished_at: UtcDatetime | None = None


class VintedWebhookAck(BaseModel):
    """``POST /vinted/webhooks/dotb`` — the 2xx the delivery retries stop at."""

    status: Literal["accepted", "duplicate"]
    event_id: str
    event_type: str | None = None


__all__ = [
    "SyncRunStatus",
    "SyncTrigger",
    "VintedAccountListResponse",
    "VintedAccountRead",
    "VintedEventListResponse",
    "VintedEventRead",
    "VintedOrderDetailResponse",
    "VintedOrderItemRead",
    "VintedOrderListResponse",
    "VintedOrderRead",
    "VintedSyncRequest",
    "VintedSyncResponse",
    "VintedSyncRunRead",
    "VintedSyncStatusResponse",
    "VintedWebhookAck",
]

