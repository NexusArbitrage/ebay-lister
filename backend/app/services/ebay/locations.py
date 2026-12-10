"""Inventory locations — the ``merchantLocationKey`` an offer may point at.

Why this module exists: ``bulkCreateOffer`` fails the **entire batch** (and names no SKU) when an
offer's ``merchantLocationKey`` does not name an inventory location that exists on the account,
and it fails just as hard on an empty string. So both ends are handled here:

* :func:`ensure_merchant_location` lists the account's locations (1 call), creates the
  configured/default one when it is missing (1 more call) and stores the key in
  ``app_settings['ebay.default_policies']``, which is where
  :func:`~app.services.ebay.mapper.resolve_policies` looks for it;
* when nothing is configured the offer simply omits ``merchantLocationKey`` — eBay treats the
  field as optional — so a run never depends on this call being spent (PLAN.md's 3 × ⌈N/25⌉
  publish maths stays true).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ValidationAppError
from app.core.logging import get_logger
from app.services import settings_service
from app.services.ebay.client import EbayClient
from app.services.ebay.mapper import DEFAULT_POLICIES_KEY

logger = get_logger("ebay.locations")

#: Sell Inventory location endpoint (``POST`` creates, ``GET`` lists).
INVENTORY_LOCATION_PATH = "/sell/inventory/v1/location"

#: Created when neither ``EBAY_MERCHANT_LOCATION_KEY`` nor ``app_settings`` names a location.
DEFAULT_LOCATION_KEY = "primary"

#: ``GET /location`` page size (100 is eBay's maximum).
LOCATION_PAGE_SIZE = 100

#: Local ``422`` code when the address a new location needs is not configured.
MERCHANT_LOCATION_INCOMPLETE_CODE = "MERCHANT_LOCATION_INCOMPLETE"


@dataclass(frozen=True, slots=True)
class LocationSyncResult:
    """What ``POST /api/v1/ebay/sync/location`` did (1–2 eBay calls)."""

    key: str
    created: bool
    #: Keys that already existed on the account, before any creation.
    existing: tuple[str, ...] = ()
    #: Address sent when the location had to be created (empty when it already existed).
    address: dict[str, str] = field(default_factory=dict)
    #: ``True`` when the key was written into ``app_settings['ebay.default_policies']``.
    stored: bool = False


def list_inventory_locations(
    client: EbayClient, *, limit: int = LOCATION_PAGE_SIZE
) -> tuple[str, ...]:
    """Every inventory location key on the account (1 eBay call)."""
    payload = client.get_json(INVENTORY_LOCATION_PATH, params={"limit": max(1, int(limit))})
    entries = payload.get("locations")
    if not isinstance(entries, list):
        return ()
    keys: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("merchantLocationKey") or "").strip()
        if key and key not in keys:
            keys.append(key)
    return tuple(keys)


def build_location_details(settings: Settings | None = None) -> dict[str, Any]:
    """``LocationDetails`` for ``POST /location/{key}``, built from settings only.

    eBay needs a ``name``, an ``ENABLED`` status, at least one location type and an address with
    a country; a city and postal code are what makes the location usable for a listing, so a
    missing one is a field-mapped ``422`` naming the environment variable to fill in rather than
    a silent guess.
    """
    resolved = settings or get_settings()
    country = resolved.ebay_location_country
    city = resolved.ebay_merchant_location_city.strip()
    postal_code = resolved.ebay_merchant_location_postal_code.strip()

    missing: dict[str, str] = {}
    if not country:
        missing["country"] = "Set EBAY_MARKETPLACE_ID, or EBAY_MERCHANT_LOCATION_COUNTRY."
    if not city:
        missing["city"] = "Set EBAY_MERCHANT_LOCATION_CITY."
    if not postal_code:
        missing["postal_code"] = "Set EBAY_MERCHANT_LOCATION_POSTAL_CODE."
    if missing:
        raise ValidationAppError(
            "An eBay inventory location needs a country, a city and a postal code.",
            code=MERCHANT_LOCATION_INCOMPLETE_CODE,
            details={
                "fields": missing,
                "missing": sorted(missing),
                "hint": "Or point EBAY_MERCHANT_LOCATION_KEY at an existing inventory location.",
            },
        )

    return {
        "location": {
            "address": {
                "country": country,
                "city": city,
                "postalCode": postal_code,
            }
        },
        "name": resolved.ebay_merchant_location_name.strip() or "Default warehouse",
        "merchantLocationStatus": "ENABLED",
        "locationTypes": ["WAREHOUSE"],
    }


def create_inventory_location(
    client: EbayClient,
    key: str,
    details: dict[str, Any] | None = None,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Create one location (1 eBay call — a ``204`` on success); returns what was sent."""
    body = details if details is not None else build_location_details(settings)
    client.post(f"{INVENTORY_LOCATION_PATH}/{quote(key, safe='')}", body)
    return body


def resolve_location_key(db: Session, settings: Settings | None = None) -> str:
    """``app_settings`` → ``EBAY_MERCHANT_LOCATION_KEY`` → :data:`DEFAULT_LOCATION_KEY`."""
    resolved = settings or get_settings()
    stored = _stored_policies(db).get("merchant_location_key")
    return (
        str(stored or "").strip()
        or resolved.ebay_merchant_location_key.strip()
        or DEFAULT_LOCATION_KEY
    )


def ensure_merchant_location(
    db: Session, client: EbayClient, *, settings: Settings | None = None
) -> LocationSyncResult:
    """Make sure the merchant location exists on the account and store its key for offers."""
    resolved = settings or get_settings()
    key = resolve_location_key(db, resolved)
    existing = list_inventory_locations(client)

    if key in existing:
        stored = _remember_location_key(db, key)
        db.flush()
        logger.info("eBay inventory location %s already exists; reusing it", key)
        return LocationSyncResult(key=key, created=False, existing=existing, stored=stored)

    details = build_location_details(resolved)
    create_inventory_location(client, key, details)
    stored = _remember_location_key(db, key)
    db.flush()
    address = dict(details["location"]["address"])
    logger.info(
        "Created eBay inventory location %s (%s %s) for %s",
        key,
        address["city"],
        address["postalCode"],
        resolved.ebay_marketplace_id,
    )
    return LocationSyncResult(
        key=key,
        created=True,
        existing=existing,
        address=address,
        stored=stored,
    )


def _stored_policies(db: Session) -> dict[str, Any]:
    stored = settings_service.get_value(db, DEFAULT_POLICIES_KEY, {}) or {}
    return stored if isinstance(stored, dict) else {}


def _remember_location_key(db: Session, key: str) -> bool:
    """Persist ``key`` as the publisher's merchant location (never overwrite an operator's)."""
    stored = _stored_policies(db)
    if str(stored.get("merchant_location_key") or "").strip():
        return False
    updated = dict(stored)
    updated["merchant_location_key"] = key
    settings_service.set_value(
        db,
        DEFAULT_POLICIES_KEY,
        updated,
        description="eBay policy ids used by the publisher; filled by the sync routes.",
    )
    return True


__all__ = [
    "DEFAULT_LOCATION_KEY",
    "INVENTORY_LOCATION_PATH",
    "LOCATION_PAGE_SIZE",
    "MERCHANT_LOCATION_INCOMPLETE_CODE",
    "LocationSyncResult",
    "build_location_details",
    "create_inventory_location",
    "ensure_merchant_location",
    "list_inventory_locations",
    "resolve_location_key",
]
