"""The swappable Vinted provider boundary.

Everything above this line (:mod:`app.services.vinted.sync`, the API routes, the tests) talks
to :class:`VintedProvider`, never to ``httpx``. :class:`app.services.vinted.dotb.DotbVintedClient`
is the one real implementation (the Dotb Public REST API v1); tests swap in a fake provider
that answers the same shapes with no socket.

Phase 1A was **read-only**: four order reads plus ten write stubs, every one of which raises
:class:`~app.services.vinted.errors.VintedWriteDisabledError` before any transport call.
Stage 2A implements the **Dotb pending-item** half behind ``VINTED_WRITE_ENABLED``:

* writes — ``create_item`` (``POST /items``), ``update_item`` (``PATCH /items/{id}``),
  ``delete_item`` (``DELETE /items/{id}``) and ``upload_item_photo``
  (``POST /items/{id}/photos``, multipart);
* reads — ``get_item``, ``list_items`` and the taxonomy that feeds the editor
  (``list_catalogs``, ``get_catalog_options``, ``search_brands``, ``list_colors``).

None of that touches Vinted: a Dotb pending item has no Vinted footprint at all. Stage 2B adds
the three **schedule** writes behind ``VINTED_DIRECT_PUBLISH_ENABLED`` too — ``schedule_publish``
(``POST /items/{id}/schedule``), ``cancel_scheduled_publish`` (``DELETE /items/{id}/schedule``)
and ``schedule_bulk_publish`` (``POST /items/schedule``) — because those do act on Vinted, even
the ``publish: false`` Vinted draft. The four order writes (``pack_order``, ``unpack_order``,
``order_shipping_label``, ``set_order_note``) are still stubs that refuse even when both gates
are open.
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

    # --- reads (Stage 2A: the item drafts and their taxonomy) --------------- #
    def get_item(self, item_id: str) -> dict[str, Any]:
        """``GET /items/{id}`` — one Dotb item."""
        ...

    def list_items(
        self,
        *,
        status: str | None = None,
        account_id: str | None = None,
        limit: int = 25,
        cursor: str | None = None,
    ) -> DotbPage:
        """``GET /items`` — one page of Dotb items (pending by default)."""
        ...

    def list_catalogs(
        self, *, country: str | None = None, depth: int | None = None
    ) -> list[dict[str, Any]]:
        """``GET /catalogs`` — the Vinted catalog tree for one country."""
        ...

    def get_catalog_options(
        self, catalog_id: int, *, country: str | None = None
    ) -> dict[str, Any]:
        """``GET /catalogs/{catalog_id}/options`` — conditions, sizes, attributes, parcel."""
        ...

    def search_brands(self, q: str, *, limit: int = 25) -> list[dict[str, Any]]:
        """``GET /brands?q=`` — search Vinted brands (``q`` is required)."""
        ...

    def list_colors(self, *, country: str | None = None) -> list[dict[str, Any]]:
        """``GET /colors`` — every Vinted color."""
        ...

    # --- writes (behind VINTED_WRITE_ENABLED: Dotb pending items only) ----- #
    def create_item(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /items`` — create a pending Dotb item."""
        ...

    def update_item(self, item_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``PATCH /items/{id}`` — update a pending Dotb item."""
        ...

    def delete_item(self, item_id: str) -> dict[str, Any]:
        """``DELETE /items/{id}`` — delete a pending Dotb item."""
        ...

    def upload_item_photo(
        self,
        item_id: str,
        *,
        filename: str,
        content: bytes,
        content_type: str,
    ) -> dict[str, Any]:
        """``POST /items/{id}/photos`` — append one photo to a pending Dotb item."""
        ...

    # --- writes (behind VINTED_DIRECT_PUBLISH_ENABLED too: they act on Vinted) -- #
    def schedule_publish(self, item_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /items/{id}/schedule`` — queue one item's publish (``publish: false`` → draft)."""
        ...

    def cancel_scheduled_publish(self, item_id: str) -> dict[str, Any]:
        """``DELETE /items/{id}/schedule`` — cancel a scheduled publish."""
        ...

    def schedule_bulk_publish(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /items/schedule`` — schedule publishes in bulk, one ``scheduled_at`` each."""
        ...

    # --- writes that still refuse even with both gates open (order actions) --- #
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
