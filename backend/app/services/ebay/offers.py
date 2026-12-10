"""Stage 2 (``bulkCreateOffer``) and stage 3 (``bulkPublishOffer``).

Two calls instead of one per item, and they stay separate on purpose: an offer that is created
but not published is recoverable (re-running stage 3 publishes it), whereas collapsing the
stages would hide which half of a listing actually exists on eBay.

Because the stages are separate, a run can end with an offer on eBay that our ledger only
partly knows about — created, never published. Asking eBay to create a *second* offer for that
SKU answers ``25002`` ("Offer entity already exists"), so the single-offer endpoints are
wrapped here too: :func:`find_offer_id` names the offer behind a SKU and
:func:`update_offer` replaces it with the payload the next attempt built.

The offer collection is **not** walkable: ``GET /sell/inventory/v1/offer`` requires a ``sku`` and
answers ``25707`` ("missing or invalid sku") without one. Inventory sync therefore reads offers
with :func:`get_offers_for_sku`, one metered call per SKU, and treats a ``404`` as "no offer yet".
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

from app.services.ebay.bulk import BulkResponse, post_bulk
from app.services.ebay.chunking import DEFAULT_CHUNK_SIZE
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayApiError

#: Sell Inventory bulk endpoints (PLAN.md §4.6 steps 4-5).
BULK_CREATE_OFFER_PATH = "/sell/inventory/v1/bulk_create_offer"
BULK_PUBLISH_OFFER_PATH = "/sell/inventory/v1/bulk_publish_offer"

#: The single-offer endpoints (``getOffers`` / ``updateOffer``), used to recover a SKU whose
#: offer already exists instead of failing the run.
OFFERS_PATH = "/sell/inventory/v1/offer"
OFFER_PATH = "/sell/inventory/v1/offer/{offerId}"
#: ``POST`` with no body: ends the *offer* (and its active listing) at eBay's end.
OFFER_WITHDRAW_PATH = "/sell/inventory/v1/offer/{offerId}/withdraw"

#: eBay's error for "this SKU already has an offer" — the reason a retry must reuse it.
OFFER_EXISTS_ERROR_ID = 25002
#: The words eBay uses in that error. Matching them keeps the recovery off every other
#: ``25002`` eBay reports (it is also the generic "invalid data" id).
OFFER_EXISTS_HINT = "already exist"

#: Offer statuses whose offer can still be updated (a published one is live and immutable).
UPDATABLE_OFFER_STATUSES = frozenset({"UNPUBLISHED", "PUBLISHED_WITH_CHANGES"})

#: Offer statuses that mean "there is a live listing behind this offer".
LIVE_OFFER_STATUSES = frozenset({"PUBLISHED", "PUBLISHED_WITH_CHANGES"})


def bulk_create_offer(
    client: EbayClient,
    offers: Sequence[dict[str, Any]],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[BulkResponse]:
    """Create the offers for ≤ 25 inventory items per call; each result carries ``offerId``."""
    return post_bulk(client, BULK_CREATE_OFFER_PATH, offers, chunk_size=chunk_size)


def bulk_publish_offer(
    client: EbayClient,
    offer_ids: Sequence[str],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[BulkResponse]:
    """Publish ≤ 25 offers per call; each result carries the eBay ``listingId``."""
    requests: list[dict[str, Any]] = [{"offerId": offer_id} for offer_id in offer_ids if offer_id]
    return post_bulk(
        client, BULK_PUBLISH_OFFER_PATH, requests, chunk_size=chunk_size, key_field="offerId"
    )


def withdraw_offer(client: EbayClient, offer_id: str) -> dict[str, Any]:
    """End one offer — and the active listing behind it — at eBay's end (1 call).

    eBay answers ``200`` with the ``listingId`` that was withdrawn. This is the "end listing"
    button on the inventory tab: it is deliberately one offer at a time, because ending stock an
    operator did not mean to end is not something to batch.
    """
    return client.post_json(OFFER_WITHDRAW_PATH.format(offerId=quote(offer_id, safe="")))


def get_offers_for_sku(
    client: EbayClient,
    sku: str,
    *,
    marketplace_id: str = "",
) -> list[dict[str, Any]]:
    """Every offer eBay holds for ``sku`` (``GET /sell/inventory/v1/offer?sku=…``).

    ``sku`` is mandatory: eBay refuses to list the collection account-wide (``25707``, "missing
    or invalid sku"), which is why inventory sync asks once per SKU instead of paging a feed.
    A ``404`` is not a failure — it means the SKU has no offer yet (``NOT_LISTED``), so it reads
    as an empty list. ``marketplace_id`` narrows the answer at eBay's end; the caller still
    matches the rows it gets back, because one SKU can carry an offer per marketplace.
    """
    params: dict[str, Any] = {"sku": sku}
    if marketplace_id:
        params["marketplace_id"] = marketplace_id
    try:
        payload = client.get_json(OFFERS_PATH, params=params)
    except EbayApiError as exc:
        if exc.http_status == 404:
            return []
        raise
    offers = payload.get("offers")
    if not isinstance(offers, list):
        return []
    return [offer for offer in offers if isinstance(offer, dict)]


def find_offer_id(client: EbayClient, sku: str, *, marketplace_id: str = "") -> str:
    """The ``offerId`` of ``sku``'s offer on ``marketplace_id``, or ``""`` when it has none.

    An unpublished offer wins when eBay reports several: that is the only shape
    :func:`update_offer` can still replace, and it is what a run that died before publishing
    leaves behind.
    """
    wanted = marketplace_id.strip().upper()

    def matches(offer: Mapping[str, Any]) -> bool:
        offer_marketplace = str(offer.get("marketplaceId") or "").strip().upper()
        return not wanted or not offer_marketplace or offer_marketplace == wanted

    rows = [
        offer
        for offer in get_offers_for_sku(client, sku, marketplace_id=marketplace_id)
        if matches(offer)
    ]
    rows.sort(
        key=lambda offer: str(offer.get("status") or "").upper() not in UPDATABLE_OFFER_STATUSES
    )
    for offer in rows:
        offer_id = str(offer.get("offerId") or "").strip()
        if offer_id:
            return offer_id
    return ""


def update_offer(client: EbayClient, offer_id: str, offer: dict[str, Any]) -> dict[str, Any]:
    """Replace an existing offer with ``offer`` (``PUT /sell/inventory/v1/offer/{offerId}``).

    ``offerId`` is never sent in the body: eBay keys the offer off the path and rejects a body
    that repeats the identifier.
    """
    body = {key: value for key, value in offer.items() if key != "offerId"}
    return client.put_json(OFFER_PATH.format(offerId=offer_id), body)


def is_existing_offer_error(errors: Sequence[Mapping[str, Any]]) -> bool:
    """``True`` when eBay refused to create an offer because that SKU already has one.

    Both halves of the signature are required: ``25002`` is also eBay's generic "invalid data"
    id, so the message is what distinguishes "you already created this offer" (recoverable by
    looking it up) from a genuinely invalid payload (which must stay a failure).
    """
    for error in errors or ():
        code = str(error.get("errorId") or error.get("code") or "").strip()
        if code != str(OFFER_EXISTS_ERROR_ID):
            continue
        text = " ".join(
            str(error.get(field) or "") for field in ("message", "longMessage")
        ).lower()
        if OFFER_EXISTS_HINT in text:
            return True
    return False


__all__ = [
    "BULK_CREATE_OFFER_PATH",
    "BULK_PUBLISH_OFFER_PATH",
    "LIVE_OFFER_STATUSES",
    "OFFERS_PATH",
    "OFFER_EXISTS_ERROR_ID",
    "OFFER_EXISTS_HINT",
    "OFFER_PATH",
    "OFFER_WITHDRAW_PATH",
    "UPDATABLE_OFFER_STATUSES",
    "bulk_create_offer",
    "bulk_publish_offer",
    "find_offer_id",
    "get_offers_for_sku",
    "is_existing_offer_error",
    "update_offer",
    "withdraw_offer",
]

