"""Product → eBay payload mapping, plus policy resolution (PLAN.md §4.6).

Two pure payload builders and one resolver. Keeping them out of the publisher means the
payload shape can be asserted in isolation, and Step 6 never has to guess why eBay returned a
400: everything eBay receives is produced here from local rows only — **no network calls in
this module**.

Deliberate details:

* ``description`` is copied **verbatim** from ``product.description``. Step 4 already applied
  the owner's SEO rules; re-writing the copy here would double-append product codes and
  re-introduce the condition prose the rules forbid.
* ``imageUrls`` are the *R2 public URLs* (D8). eBay never receives a local file.
* Policy ids resolve **cache → ``app_settings`` → env**; a missing one is a local ``422``,
  raised before any eBay call is spent.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ValidationAppError
from app.db.enums import EbayPolicyType, ListingFormat
from app.models.ebay import EbayPolicy
from app.services import settings_service

if TYPE_CHECKING:  # pragma: no cover - import cycle guard for typing only
    from app.models.photo import Photo
    from app.models.product import Product

#: ``app_settings`` keys this module reads (PLAN.md §3.3).
DEFAULT_POLICIES_KEY = "ebay.default_policies"

#: The single error code the UI keys on when publishing cannot start.
POLICIES_UNRESOLVED_CODE = "POLICIES_UNRESOLVED"
MISSING_PRICE_CODE = "PRICE_MISSING"


@dataclass(frozen=True, slots=True)
class ResolvedPolicies:
    """The four identifiers every offer needs, however they were found."""

    fulfillment_policy_id: str
    payment_policy_id: str
    return_policy_id: str
    merchant_location_key: str
    #: ``cache`` | ``settings`` | ``env`` — which layer supplied the ids (diagnostics only).
    source: str = "settings"

    def listing_policies(self) -> dict[str, str]:
        """The ``listingPolicies`` block eBay expects on an offer."""
        return {
            "fulfillmentPolicyId": self.fulfillment_policy_id,
            "paymentPolicyId": self.payment_policy_id,
            "returnPolicyId": self.return_policy_id,
        }


# --------------------------------------------------------------------------- #
# Policy resolution
# --------------------------------------------------------------------------- #
#: ``(policy type, stored dict key, env attribute)`` for each of the three policies.
_POLICY_FIELDS: tuple[tuple[EbayPolicyType, str, str], ...] = (
    (EbayPolicyType.FULFILLMENT, "fulfillment", "ebay_fulfillment_policy_id"),
    (EbayPolicyType.PAYMENT, "payment", "ebay_payment_policy_id"),
    (EbayPolicyType.RETURN, "return", "ebay_return_policy_id"),
)


def resolve_policies(db: Session, settings: Settings | None = None) -> ResolvedPolicies:
    """Resolve the four identifiers, or raise a field-mapped ``422``.

    Order per policy: ``app_settings['ebay.default_policies']`` → cached default for this
    marketplace (``ebay_policies.is_default``, else the newest row) → ``.env``. Never touches
    eBay: publishing must not depend on an account call (D10).
    """
    resolved = settings or get_settings()
    stored = settings_service.get_value(db, DEFAULT_POLICIES_KEY, {}) or {}
    if not isinstance(stored, dict):
        stored = {}
    cached = cached_policy_ids(db, resolved.ebay_marketplace_id)

    found: dict[str, str] = {}
    sources: set[str] = set()
    missing: list[str] = []

    for policy_type, stored_key, env_attr in _POLICY_FIELDS:
        from_settings = str(stored.get(stored_key) or "").strip()
        from_cache = cached.get(policy_type.value, "")
        from_env = str(getattr(resolved, env_attr, "") or "").strip()
        value = from_settings or from_cache or from_env
        if value:
            found[stored_key] = value
            sources.add("settings" if from_settings else ("cache" if from_cache else "env"))
        else:
            missing.append(stored_key)

    merchant_location = str(stored.get("merchant_location_key") or "").strip() or (
        resolved.ebay_merchant_location_key.strip()
    )
    if merchant_location:
        found["merchant_location_key"] = merchant_location
        if not stored.get("merchant_location_key"):
            sources.add("env")
    else:
        missing.append("merchant_location_key")

    if missing:
        raise ValidationAppError(
            "eBay business policies are not resolved yet.",
            code=POLICIES_UNRESOLVED_CODE,
            details={
                "fields": {field: _policy_hint(field) for field in missing},
                "missing": missing,
                "marketplace_id": resolved.ebay_marketplace_id,
                "hint": "Run POST /api/v1/ebay/sync/policies or fill the EBAY_*_POLICY_ID values.",
            },
        )

    source = "settings" if "settings" in sources else ("cache" if "cache" in sources else "env")
    return ResolvedPolicies(
        fulfillment_policy_id=found["fulfillment"],
        payment_policy_id=found["payment"],
        return_policy_id=found["return"],
        merchant_location_key=found["merchant_location_key"],
        source=source,
    )


def cached_policy_ids(db: Session, marketplace_id: str) -> dict[str, str]:
    """Default cached policy id per type for ``marketplace_id`` (``{}`` when unsynced).

    Rows are walked newest-first; the first ``is_default`` row per type wins, and
    non-defaults only fill a type that has no default yet.
    """
    rows = list(
        db.scalars(
            select(EbayPolicy)
            .where(EbayPolicy.marketplace_id == marketplace_id)
            .order_by(EbayPolicy.fetched_at.desc(), EbayPolicy.id.desc())
        )
    )
    chosen: dict[str, str] = {}
    defaulted: set[str] = set()
    for row in rows:
        key = _policy_key(row.policy_type)
        if row.is_default and key not in defaulted:
            chosen[key] = row.ebay_policy_id
            defaulted.add(key)
        elif key not in chosen:
            chosen[key] = row.ebay_policy_id
    return chosen


def _policy_key(policy_type: EbayPolicyType | str) -> str:
    return policy_type.value if isinstance(policy_type, EbayPolicyType) else str(policy_type)


def _policy_hint(field: str) -> str:
    """Short, actionable message shown next to the missing policy in the UI."""
    return {
        "fulfillment": "Sync business policies or set EBAY_FULFILLMENT_POLICY_ID.",
        "payment": "Sync business policies or set EBAY_PAYMENT_POLICY_ID.",
        "return": "Sync business policies or set EBAY_RETURN_POLICY_ID.",
        "merchant_location_key": "Set EBAY_MERCHANT_LOCATION_KEY to an eBay inventory location.",
    }.get(field, "Resolve this eBay identifier before publishing.")


# --------------------------------------------------------------------------- #
# Images
# --------------------------------------------------------------------------- #
def order_photos_for_listing(photos: Iterable[Photo]) -> list[Photo]:
    """Primary photo first, then the reviewer's order (``sort_index``), de-duplicated."""
    ordered = sorted(
        photos,
        key=lambda photo: (not photo.is_primary, photo.sort_index, photo.id),
    )
    seen: set[int] = set()
    unique: list[Photo] = []
    for photo in ordered:
        if photo.id in seen:
            continue
        seen.add(photo.id)
        unique.append(photo)
    return unique


def image_urls(photos: Iterable[Photo], settings: Settings | None = None) -> list[str]:
    """R2 URLs in listing order, capped at ``EBAY_MAX_IMAGES_PER_LISTING``.

    Photos without an ``r2_url`` are skipped rather than faked: by the time this runs the
    upload stage has written the URL, so a gap means a failed upload, and eBay would reject
    the whole item for a broken URL.
    """
    resolved = settings or get_settings()
    limit = max(1, int(resolved.ebay_max_images_per_listing))
    urls: list[str] = []
    for photo in order_photos_for_listing(photos):
        url = (photo.r2_url or "").strip()
        if not url or url in urls:
            continue
        urls.append(url)
        if len(urls) >= limit:
            break
    return urls


# --------------------------------------------------------------------------- #
# Payloads
# --------------------------------------------------------------------------- #
def build_inventory_item_payload(
    product: Product,
    photo_urls: Iterable[str],
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """The ``InventoryItem`` for stage 1 (``bulkCreateOrReplaceInventoryItem``).

    ``condition`` comes from the review UI (defaulting to ``EBAY_DEFAULT_CONDITION``),
    quantity from the product (always 1 in Phase 1, D17) and the description is passed
    through untouched.
    """
    resolved = settings or get_settings()
    brand = (product.brand or "").strip()
    aspects = normalise_aspects(product.item_specifics)
    if brand and not any(name.lower() == "brand" for name in aspects):
        # eBay's item specifics usually require Brand; the dedicated field is mirrored into
        # aspects so a listing never fails on a missing required aspect.
        aspects["Brand"] = [brand]

    body: dict[str, Any] = {
        "title": (product.title or "").strip(),
        "description": product.description or "",
        "imageUrls": list(photo_urls),
    }
    if brand:
        body["brand"] = brand
    body["aspects"] = aspects

    return {
        "sku": product.sku_code,
        "product": body,
        "condition": (product.condition_code or resolved.ebay_default_condition).strip(),
        "availability": {
            "shipToLocationAvailability": {"quantity": max(1, int(product.quantity or 1))}
        },
    }


def build_offer_payload(
    product: Product,
    policies: ResolvedPolicies,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """The ``Offer`` for stage 2 (``bulkCreateOffer``): fixed price, qty 1, cached policies."""
    resolved = settings or get_settings()
    price = money_value(product.price_cents)
    return {
        "sku": product.sku_code,
        "marketplaceId": resolved.ebay_marketplace_id,
        "format": ListingFormat.FIXED_PRICE.value,
        "availableQuantity": max(1, int(product.quantity or 1)),
        "categoryId": (product.category_id or "").strip(),
        "listingDescription": product.description or "",
        "listingPolicies": policies.listing_policies(),
        "pricingSummary": {
            "price": {
                "value": price,
                "currency": product.currency or resolved.ebay_default_currency,
            }
        },
        "merchantLocationKey": policies.merchant_location_key,
    }


def money_value(price_cents: int | None) -> str:
    """``1234`` → ``"12.34"``; a missing/non-positive price is a ``422``, not a silent zero."""
    if price_cents is None or int(price_cents) <= 0:
        raise ValidationAppError(
            "A price greater than zero is required before publishing.",
            code=MISSING_PRICE_CODE,
            details={"fields": {"price_cents": "Set a price before publishing."}},
        )
    cents = int(price_cents)
    return f"{cents // 100}.{cents % 100:02d}"


def normalise_aspects(item_specifics: dict[str, Any] | None) -> dict[str, list[str]]:
    """Coerce stored specifics into eBay's ``{name: [values]}`` shape.

    The review UI stores flat ``{name: "value"}`` pairs; a caller may already supply lists.
    Blank names/values are dropped so eBay never sees empty aspects.
    """
    aspects: dict[str, list[str]] = {}
    for raw_name, raw_value in (item_specifics or {}).items():
        name = str(raw_name).strip()
        if not name:
            continue
        values = raw_value if isinstance(raw_value, list | tuple) else [raw_value]
        cleaned = [str(value).strip() for value in values if str(value).strip()]
        if cleaned:
            aspects[name] = cleaned
    return aspects


__all__ = [
    "DEFAULT_POLICIES_KEY",
    "MISSING_PRICE_CODE",
    "POLICIES_UNRESOLVED_CODE",
    "ResolvedPolicies",
    "build_inventory_item_payload",
    "build_offer_payload",
    "cached_policy_ids",
    "image_urls",
    "money_value",
    "normalise_aspects",
    "order_photos_for_listing",
    "resolve_policies",
]
