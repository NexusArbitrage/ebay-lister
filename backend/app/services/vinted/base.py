"""The swappable Vinted provider boundary.

Everything above this line (:mod:`app.services.vinted.sync`, the API routes, the tests) talks
to :class:`VintedProvider`, never to ``httpx``. :class:`app.services.vinted.dotb.DotbVintedClient`
is the one real implementation (the Dotb Public REST API v1); tests swap in a fake provider
that answers the same shapes with no socket.

Phase 1A is **read-only**: four read methods (accounts, orders, one order, events) plus the
ten write stubs, every one of which raises
:class:`~app.services.vinted.errors.VintedWriteDisabledError` before any transport call.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

#: The optional blocks every order read asks Dotb to expand (one request, no extra calls).
ORDERS_INCLUDE = "items,buyer,account,flow_events"

#: The order event types Phase 1A polls (``publish.*`` and the rest are ignored on purpose).
ORDER_EVENT_TYPES: tuple[str, ...] = (
    "order.created",
    "order.status_changed",
    "order.claim_opened",
)


@dataclass(frozen=True, slots=True)
class DotbPage:
    """One keyset-paginated Dotb list response (``/orders`` or ``/events``)."""

    data: list[dict[str, Any]] = field(default_factory=list)
    has_more: bool = False
    next_cursor: str | None = None


@runtime_checkable
class VintedProvider(Protocol):
    """What the sync and the API need from a Vinted provider."""

    @property
    def calls(self) -> int:
        """Outbound HTTP requests this provider has made (the sync reports the delta)."""
        ...

    # --- reads (Phase 1A) ------------------------------------------------- #
    def list_accounts(self) -> list[dict[str, Any]]:
        """``GET /accounts`` — the Vinted accounts connected to the token."""
        ...

    def list_orders(
        self,
        *,
        status: str | None = None,
        account_id: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
        sort: str | None = None,
        include: str = ORDERS_INCLUDE,
    ) -> DotbPage:
        """``GET /orders`` — one page of Dotb's synced orders."""
        ...

    def get_order(self, order_id: str, *, include: str = ORDERS_INCLUDE) -> dict[str, Any]:
        """``GET /orders/{id}`` — one order with its optional blocks expanded."""
        ...

    def list_events(
        self,
        *,
        types: str | None = None,
        since: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> DotbPage:
        """``GET /events`` — one page of events, oldest first."""
        ...

    # --- writes (all refused in Phase 1A) --------------------------------- #
    def create_item(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /items`` — create a pending Dotb item."""
        ...

    def update_item(self, item_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``PATCH /items/{id}`` — update a pending Dotb item."""
        ...

    def delete_item(self, item_id: str) -> dict[str, Any]:
        """``DELETE /items/{id}`` — delete a pending Dotb item."""
        ...

    def schedule_publish(self, item_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /items/{id}/schedule`` — schedule one item's publish."""
        ...

    def cancel_scheduled_publish(self, item_id: str) -> dict[str, Any]:
        """``DELETE /items/{id}/schedule`` — cancel a scheduled publish."""
        ...

    def schedule_bulk_publish(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /items/schedule`` — schedule publishes in bulk."""
        ...

    def pack_order(self, order_id: str) -> dict[str, Any]:
        """``POST /orders/{id}/pack`` — mark an order as packed."""
        ...

    def unpack_order(self, order_id: str) -> dict[str, Any]:
        """``POST /orders/{id}/unpack`` — mark an order as unpacked."""
        ...

    def order_shipping_label(self, order_id: str) -> dict[str, Any]:
        """``POST /orders/{id}/shipping-label`` — order the shipping label."""
        ...

    def set_order_note(self, order_id: str, note: str) -> dict[str, Any]:
        """``PATCH /orders/{id}/note`` — set Dotb's private note on an order."""
        ...


__all__ = ["ORDER_EVENT_TYPES", "ORDERS_INCLUDE", "DotbPage", "VintedProvider"]
