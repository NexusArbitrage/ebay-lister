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
* ``bulkCreateOrReplaceInventoryItem`` requires a **SKU and a locale on every item** (error
  ``25733`` otherwise), so both are set here rather than left to the caller: the SKU is
  validated and the locale is the marketplace's language spelled with an underscore
  (``en_GB``) — the ``Content-Language`` header keeps the hyphenated form.
* ``bulkCreateOffer`` is equally unforgiving about a *batch*: it carries the marketplace's **own
  currency** (``GBP`` on ``EBAY_GB`` — a USD price fails the whole call with error ``25016``), a
  non-empty ``listingDescription`` and a numeric ``categoryId`` (eBay only publishes under a
  leaf category, which the approval check enforces). ``merchantLocationKey`` is only sent when
  one is configured: eBay treats it as optional and rejects an empty string, so a blank key is
  omitted instead of sent (and ``POST /api/v1/ebay/sync/location`` can create one).
* **``brand`` and ``mpn`` travel together** (eBay's ``BrandMPN`` rule). Both are resolved from
  the product's own columns *and* from ``item_specifics`` (case-insensitively, trimmed), and a
  product with a brand but no part number gets eBay's own placeholder — ``Does not apply`` —
  instead of a rejection. When both are blank both keys are omitted, which is the pair eBay
  accepts for a product that genuinely has neither.
* Policy ids resolve **product → postage preset → cache → ``app_settings`` → env**; a missing
  one is a local ``422``, raised before any eBay call is spent. The product layer is the P3
  override: a row may name a `postage_preset` (a parcel class from
  ``app_settings['ebay.postage_presets']``) or a raw `fulfillment_policy_id`, and either one
  beats the account default for that item only. An item that names neither still ships under
  the document's ``default`` class, and that class's own blank id is the seeded state, so it
  falls through to the account layers above. A preset that is not configured is a field-mapped
  ``422`` — never a silent downgrade to the default postage class.
* ``condition`` is checked against the leaf category's **allowed grades** from the Sell
  Metadata cache (:mod:`app.services.ebay.metadata`, 0 calls here): a granular used grade the
  category does not publish is collapsed to ``USED_EXCELLENT`` (``3000``, eBay's "Used") when
  that *is* allowed, and anything else fails as a field-mapped ``422`` naming the permitted
  conditions — instead of eBay rejecting the whole bulk batch with ``25002``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ValidationAppError
from app.db.enums import EbayPolicyType, ListingFormat
from app.models.ebay import EbayPolicy
from app.services import settings_service
from app.services.ebay import metadata, postage, taxonomy

if TYPE_CHECKING:  # pragma: no cover - import cycle guard for typing only
    from app.models.photo import Photo
    from app.models.product import Product

#: ``app_settings`` keys this module reads (PLAN.md §3.3).
DEFAULT_POLICIES_KEY = "ebay.default_policies"
#: Parcel-class presets — re-exported so callers need one import, not two.
POSTAGE_PRESETS_KEY = postage.POSTAGE_PRESETS_KEY

#: eBay's ``BrandMPN`` pair: the two ``InventoryItem.product`` keys that must be sent together.
BRAND_KEY = "brand"
MPN_KEY = "mpn"
#: Aspect names the pair is also read from — compared case-insensitively, trimmed. Both are
#: :data:`taxonomy.ASPECT_ALIASES`, so the approval gate, the aspect-fill merge and the payload
#: share one vocabulary: ``MPN`` and ``Manufacturer Part Number`` are the same fact.
BRAND_ASPECT_NAMES: tuple[str, ...] = taxonomy.ASPECT_ALIASES["brand"]
MPN_ASPECT_NAMES: tuple[str, ...] = taxonomy.ASPECT_ALIASES["mpn"]
#: What eBay documents for a product with no manufacturer part number at all.
NO_MPN = "Does not apply"

#: The single error code the UI keys on when publishing cannot start.
POLICIES_UNRESOLVED_CODE = "POLICIES_UNRESOLVED"
MISSING_PRICE_CODE = "PRICE_MISSING"
MISSING_SKU_CODE = "SKU_MISSING"
MISSING_DESCRIPTION_CODE = "DESCRIPTION_MISSING"
INVALID_CATEGORY_CODE = "CATEGORY_INVALID"
#: The category does not publish the chosen grade and cannot fall back either.
CONDITION_NOT_LISTED_CODE = "CONDITION_NOT_LISTED"
#: The product names a postage preset that ``ebay.postage_presets`` does not define.
POSTAGE_PRESET_UNKNOWN_CODE = "POSTAGE_PRESET_UNKNOWN"


@dataclass(frozen=True, slots=True)
class ResolvedPolicies:
    """The identifiers every offer needs, however they were found.

    ``merchant_location_key`` is optional: eBay's ``Offer`` treats ``merchantLocationKey`` as an
    optional field, so an account with no inventory location still gets a valid offer — the
    field is simply omitted rather than sent empty (eBay rejects ``""``).
    """

    fulfillment_policy_id: str
    payment_policy_id: str
    return_policy_id: str
    merchant_location_key: str = ""
    #: ``product`` | ``preset`` | ``cache`` | ``settings`` | ``env`` — which layer supplied the
    #: ids (diagnostics only; ``product``/``preset`` mean this item overrode the default postage).
    source: str = "settings"
    #: The postage preset this item ships under, when one was named (diagnostics only).
    postage_preset: str = ""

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


def resolve_policies(
    db: Session,
    settings: Settings | None = None,
    *,
    product: Any | None = None,
) -> ResolvedPolicies:
    """Resolve the identifiers, or raise a field-mapped ``422``.

    Order per policy: ``app_settings['ebay.default_policies']`` → cached default for this
    marketplace (``ebay_policies.is_default``, else the newest row) → ``.env``. Never touches
    eBay: publishing must not depend on an account call (D10). The merchant location key is
    resolved the same way but never blocks a run — see :class:`ResolvedPolicies`.

    Pass ``product`` to let a single item override its **postage**: the row's own
    ``fulfillment_policy_id`` wins, then the policy behind its ``postage_preset`` (see
    :func:`product_policy_override`). Payment and return stay account-wide — they are not
    per-item facts, and splitting them would fragment the seller's checkout settings.
    """
    resolved = settings or get_settings()
    stored = settings_service.get_value(db, DEFAULT_POLICIES_KEY, {}) or {}
    if not isinstance(stored, dict):
        stored = {}
    cached = cached_policy_ids(db, resolved.ebay_marketplace_id)
    # Resolved up front so an unknown preset raises its own 422 ("that parcel class does not
    # exist") instead of being misreported as "policies are not resolved yet".
    postage_policy_id, postage_source, postage_preset = product_policy_override(db, product)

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

    # The product layer is applied last, so it beats every account-wide layer.
    if postage_policy_id:
        found["fulfillment"] = postage_policy_id
        sources.add(postage_source)
        if "fulfillment" in missing:
            missing.remove("fulfillment")

    merchant_location = str(stored.get("merchant_location_key") or "").strip() or (
        resolved.ebay_merchant_location_key.strip()
    )
    if merchant_location:
        found["merchant_location_key"] = merchant_location
        if not stored.get("merchant_location_key"):
            sources.add("env")
    # A blank key is *not* a blocker: merchantLocationKey is optional on an Offer. Sending an
    # empty string would fail the whole bulk call, so the payload omits the field instead.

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
        merchant_location_key=found.get("merchant_location_key", ""),
        source=postage_source or source,
        postage_preset=postage_preset,
    )


def product_policy_override(db: Session, product: Any | None) -> tuple[str, str, str]:
    """The fulfillment id one product names — plus the layer and preset behind it.

    ``("", "", "")`` means "inherit the account default", which is what every row did before
    P3. An explicit ``fulfillment_policy_id`` beats a ``postage_preset`` (it is the manual
    override for the one-off policy the presets do not cover); a preset whose policy id is
    blank is the same thing spelled as a parcel class, so it inherits too.

    A row that names **nothing** is not an override either, but it still ships under the
    account's standard class: ``ebay.postage_presets['default']``. That is what the Settings
    radio edits, and it costs nothing on a fresh install because the seeded default
    (``small_parcel``) has no policy id of its own — so the pre-P3 inheritance still wins.

    Raises a field-mapped ``422`` when the named preset is not configured: shipping under a
    different postage class than the operator picked is a worse outcome than a refusal.
    """
    if product is None:
        return "", "", ""
    explicit = str(getattr(product, "fulfillment_policy_id", "") or "").strip()
    if explicit:
        return explicit, "product", ""
    name = str(getattr(product, "postage_preset", "") or "").strip().lower()

    document = settings_service.get_value(db, postage.POSTAGE_PRESETS_KEY, None)
    if not name:
        # No class named: the document's default class is the account's standard postage. A
        # blank id there is the seeded state, and then this reports "no override" as before.
        standard = postage.default_preset(document)
        if not standard.fulfillment_policy_id:
            return "", "", ""
        return standard.fulfillment_policy_id, "preset", standard.name

    preset = postage.find_preset(document, name)
    if preset is None:
        raise unknown_preset_error(name, document)
    source = "preset" if preset.fulfillment_policy_id else ""
    return preset.fulfillment_policy_id, source, preset.name


def unknown_preset_error(name: str, document: Any = None) -> ValidationAppError:
    """The field-mapped ``422`` for a preset the operator picked but that does not exist.

    Shared so the *edit* surface can refuse the value where it was typed (see
    :func:`validate_postage_preset`) with exactly the error publishing would raise.
    """
    return ValidationAppError(
        f"Postage preset {name!r} is not configured.",
        code=POSTAGE_PRESET_UNKNOWN_CODE,
        details={
            "fields": {"postage_preset": "Pick one of the configured postage presets."},
            "postage_preset": name,
            "configured": postage.preset_names(document),
        },
    )


def validate_postage_preset(db: Session, name: str | None) -> None:
    """Raise :func:`unknown_preset_error` unless ``name`` is a configured preset.

    Called by the inventory editor *before* the edit is applied, so a typo in the drawer is a
    ``422`` next to the field instead of a refusal to publish the item later on.
    """
    wanted = str(name or "").strip().lower()
    if not wanted:
        return
    document = settings_service.get_value(db, postage.POSTAGE_PRESETS_KEY, None)
    if postage.find_preset(document, wanted) is None:
        raise unknown_preset_error(wanted, document)


def policies_for_product(
    db: Session,
    product: Any | None,
    policies: ResolvedPolicies,
) -> ResolvedPolicies:
    """``policies`` with this product's own postage choice applied.

    Bulk paths resolve the account defaults once — doing it per row would re-read the settings
    row and the policy cache for every SKU in the batch — and then narrow the fulfillment id
    per item with this. Returns ``policies`` untouched when the product names nothing.
    """
    fulfillment, source, preset = product_policy_override(db, product)
    if not fulfillment:
        # A preset with a blank policy id still names a parcel class — record it, ship default.
        return replace(policies, postage_preset=preset) if preset else policies
    return replace(
        policies,
        fulfillment_policy_id=fulfillment,
        source=source,
        postage_preset=preset,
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
    }.get(field, "Resolve this eBay identifier before publishing.")


# --------------------------------------------------------------------------- #
# Images
# --------------------------------------------------------------------------- #
def order_photos_for_listing(photos: Iterable[Photo]) -> list[Photo]:
    """The reviewer's order (``sort_index``), de-duplicated.

    ``sort_index`` is kept compact 0..n-1 with index 0 as the primary photo, so this matches
    what ``/review`` shows and what the AI provider receives.
    """
    ordered = sorted(photos, key=lambda photo: (photo.sort_index, photo.id))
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
    conditions: Sequence[metadata.ConditionOption] | None = None,
    aspect_constraints: Sequence[taxonomy.AspectConstraint] | None = None,
) -> dict[str, Any]:
    """The ``InventoryItem`` for stage 1 (``bulkCreateOrReplaceInventoryItem``).

    ``sku`` and ``locale`` are always present: eBay rejects the *entire* batch with error
    ``25733`` ("Valid SKU and locale information are required for all the InventoryItems in
    the request") when either is missing from any item, so a blank SKU becomes a local
    field-mapped ``422`` and the locale is derived from the marketplace (``en_GB``).

    ``condition`` comes from the review UI (defaulting to ``EBAY_DEFAULT_CONDITION``) and is
    reconciled with what the leaf category publishes — see :func:`resolve_condition`. The
    allowed grades are read from the Sell Metadata cache unless ``conditions`` is passed (an
    empty sequence means "eBay published nothing for this category", which skips the check).
    Quantity comes from the product (always 1 in Phase 1, D17) and the description is passed
    through untouched.

    ``brand`` and ``mpn`` are resolved together (see :func:`resolve_brand_and_mpn`): eBay's
    ``BrandMPN`` rule rejects an item that carries one without the other, so a brand with no
    part number is paired with ``Does not apply`` rather than sent alone. Both values are also
    mirrored into ``aspects`` — where Brand is usually a *required* aspect — without
    overwriting a key the reviewer already filled in under a different case.

    ``aspect_constraints`` is the leaf category's cached aspect list. When one is passed, every
    ``SELECTION_ONLY`` value is rewritten to eBay's own spelling (``nike`` → ``Nike``); an
    off-list value is left exactly as written rather than raising, because
    :func:`app.services.approval_service.check_item_specifics` has already refused the item and a
    payload built here must still be inspectable in eBay's own error message.

    The same list decides *which name* the pair is mirrored under: a category that asks for
    ``Manufacturer Part Number`` and publishes no ``MPN`` aspect receives the value under that
    exact name, and a draft that stored ``MPN`` is moved rather than duplicated — an ``MPN`` key
    the leaf does not list would leave the required aspect unanswered.
    """
    resolved = settings or get_settings()
    aspects = normalise_aspects(product.item_specifics)
    brand, mpn = resolve_brand_and_mpn(product, aspects)
    brand_name = _category_aspect_name(aspect_constraints, BRAND_ASPECT_NAMES, default="Brand")
    mpn_name = _category_aspect_name(aspect_constraints, MPN_ASPECT_NAMES, default="MPN")
    if brand:
        _mirror_aspect(aspects, brand_name, brand, BRAND_ASPECT_NAMES)
    if mpn:
        _mirror_aspect(aspects, mpn_name, mpn, MPN_ASPECT_NAMES)
    if aspect_constraints:
        aspects = taxonomy.canonicalise_values(aspect_constraints, aspects)

    body: dict[str, Any] = {
        "title": (product.title or "").strip(),
        # Verbatim, but never blank: eBay requires a description on the item as well.
        "description": require_description(product),
        "imageUrls": list(photo_urls),
    }
    if brand:
        body[BRAND_KEY] = brand
    if mpn:
        body[MPN_KEY] = mpn
    body["aspects"] = aspects

    category_id = str(product.category_id or "").strip()
    allowed = (
        conditions
        if conditions is not None
        else metadata.cached_conditions(resolved.ebay_marketplace_id, category_id)
    )
    condition = resolve_condition(
        (product.condition_code or resolved.ebay_default_condition),
        allowed,
        category_id=category_id,
    )

    return {
        "sku": require_sku(product),
        "locale": resolved.ebay_item_locale,
        "product": body,
        "condition": condition,
        "availability": {
            "shipToLocationAvailability": {"quantity": max(1, int(product.quantity or 1))}
        },
    }


def resolve_condition(
    code: str | None,
    conditions: Sequence[metadata.ConditionOption] | None = None,
    *,
    category_id: str = "",
) -> str:
    """The grade eBay will actually accept, or a ``422`` naming the permits of the category.

    Two things happen here, both **locally** (the allowed list is already cached):

    * a grade the category publishes is sent untouched;
    * a granular used grade it does not publish (``USED_VERY_GOOD`` / ``USED_GOOD`` /
      ``USED_ACCEPTABLE``) is collapsed to ``USED_EXCELLENT`` (``3000`` — eBay's plain "Used")
      when the category allows that. Many leaf categories publish only ``1000``/``3000``, and
      "Good" → "Used" is a *downgrade* of the claim, never an upgrade, so it cannot
      misdescribe the item.
    * anything else is a field-mapped ``422`` that lists the permitted conditions, because
      eBay would otherwise reject the whole bulk batch with ``25002`` and name no SKU.

    An unknown category (``conditions is None``/empty) skips all of it: publishing must keep
    working before anyone has opened the conditions lookup for that category.
    """
    requested = str(code or "").strip()
    if not conditions or not requested:
        return requested

    allowed = {option.condition_code for option in conditions}
    if requested in allowed:
        return requested
    if requested in metadata.COLLAPSIBLE_USED_ENUMS and metadata.USED_EXCELLENT_ENUM in allowed:
        return metadata.USED_EXCELLENT_ENUM

    permitted = metadata.describe_conditions(list(conditions))
    where = f"category {category_id}" if category_id else "this category"
    raise ValidationAppError(
        f"eBay does not accept the condition '{requested}' in {where}. "
        f"It allows: {permitted}.",
        code=CONDITION_NOT_LISTED_CODE,
        details={
            "fields": {"condition_code": f"Pick one of: {permitted}."},
            "category_id": category_id,
            "requested": requested,
            "allowed": [option.as_dict() for option in conditions],
        },
    )


def resolve_brand_and_mpn(
    product: Product, aspects: dict[str, list[str]]
) -> tuple[str, str]:
    """``(brand, mpn)`` for eBay's ``BrandMPN`` rule, from the row **and** the aspects.

    The two keys are all-or-nothing on eBay: a ``brand`` without an ``mpn`` is rejected just
    as an ``mpn`` without a ``brand`` is. So a brand with no part number is completed with
    :data:`NO_MPN` (eBay's own wording for "this product has no part number"), while a product
    with neither leaves both keys out entirely — the aspects stay exactly as stored.

    The product's dedicated columns win over ``item_specifics`` because the review form edits
    them directly; the aspects are the fallback for AI drafts that put Brand/MPN there only.
    """
    brand = _first_value(getattr(product, "brand", None), aspects, BRAND_ASPECT_NAMES)
    mpn = _first_value(getattr(product, "product_code", None), aspects, MPN_ASPECT_NAMES)
    if brand and not mpn:
        mpn = NO_MPN
    return brand, mpn


def _first_value(
    column: Any, aspects: dict[str, list[str]], names: tuple[str, ...]
) -> str:
    """The column when it holds something, else the first matching aspect value."""
    value = str(column or "").strip()
    if value:
        return value
    for wanted in names:
        for aspect_name, values in aspects.items():
            if aspect_name.strip().lower() != wanted:
                continue
            for candidate in values:
                cleaned = str(candidate).strip()
                if cleaned:
                    return cleaned
    return ""


def _category_aspect_name(
    constraints: Sequence[taxonomy.AspectConstraint] | None,
    aliases: tuple[str, ...],
    *,
    default: str,
) -> str:
    """eBay's own name for the Brand/MPN aspect in this category, else ``default``.

    A leaf category that lists ``Manufacturer Part Number`` and no ``MPN`` must be sent that exact
    name: an aspect key the category does not publish leaves its requirement unanswered. When the
    cache holds both spellings the required one wins, then the first listed.
    """
    candidates = [
        constraint
        for constraint in constraints or ()
        if constraint.name.strip().lower() in aliases
    ]
    for constraint in candidates:
        if constraint.is_required:
            return constraint.name
    return candidates[0].name if candidates else default


def _mirror_aspect(
    aspects: dict[str, list[str]],
    name: str,
    value: str,
    aliases: tuple[str, ...] | None = None,
) -> None:
    """Add ``name: [value]`` unless the reviewer already filled that aspect in.

    The comparison is case-insensitive so an AI draft's ``brand`` is never duplicated by a
    second ``Brand`` key — eBay treats the names as the same aspect and rejects the duplicate.
    ``aliases`` widens the check to every spelling of that same fact: a value stored as ``MPN``
    for a category that asks for ``Manufacturer Part Number`` is *moved* to the category's own
    name (and the stray key dropped), because one item carrying both — or only the name eBay does
    not publish — is exactly what leaves a required aspect unanswered.
    """
    group = {part.strip().lower() for part in (name, *(aliases or ()))}
    matches = [key for key in aspects if key.strip().lower() in group]
    if any(key.strip().lower() == name.strip().lower() for key in matches):
        return  # already stored under the category's own name
    for key in matches:
        aspects.pop(key, None)
    aspects[name] = [value]


def require_sku(product: Product) -> str:
    """The item's SKU, trimmed — a blank one is a local ``422``, not an eBay ``25733``.

    Every Sell Inventory call keys on the SKU, so an empty value can never be made to work;
    failing here keeps the reason ("this product has no SKU") out of eBay's generic batch
    error and inside the review form's field map.
    """
    sku = str(product.sku_code or "").strip()
    if not sku:
        raise ValidationAppError(
            "This product has no SKU, so eBay cannot create an inventory item for it.",
            code=MISSING_SKU_CODE,
            details={"fields": {"sku_code": "Assign a SKU before publishing."}},
        )
    return sku


def build_offer_payload(
    product: Product,
    policies: ResolvedPolicies,
    *,
    settings: Settings | None = None,
    price_cents: int | None = None,
) -> dict[str, Any]:
    """The ``Offer`` for stage 2 (``bulkCreateOffer``): fixed price, qty 1, cached policies.

    Only field values eBay accepts in the configured marketplace are sent: the price is in the
    marketplace's own currency, the category is a leaf id, the description is non-empty and
    ``merchantLocationKey`` appears only when a location is configured (an empty string makes
    eBay reject the *whole* bulk call, and the field is optional).

    ``price_cents`` is an optional override for callers that must send a price the product does
    not store yet (the stale-stock refresh sends the markdown-then-floor price *before* it is
    persisted, so a rejected ``PUT`` never leaves a price in our rows that eBay refused).
    """
    resolved = settings or get_settings()
    price = money_value(product.price_cents if price_cents is None else price_cents)
    payload: dict[str, Any] = {
        "sku": require_sku(product),
        "marketplaceId": resolved.ebay_marketplace_id,
        "format": ListingFormat.FIXED_PRICE.value,
        "availableQuantity": max(1, int(product.quantity or 1)),
        "categoryId": require_category_id(product),
        "listingDescription": require_description(product),
        "listingPolicies": policies.listing_policies(),
        "pricingSummary": {
            "price": {
                "value": price,
                "currency": offer_currency(product, resolved),
            }
        },
    }
    merchant_location = policies.merchant_location_key.strip()
    if merchant_location:
        payload["merchantLocationKey"] = merchant_location
    return payload


def offer_currency(product: Product, settings: Settings | None = None) -> str:
    """``GBP`` on ``EBAY_GB`` — eBay rejects a price in any other currency for a marketplace.

    ``bulk_create_offer`` answers ``400`` when ``pricingSummary.price.currency`` is not the
    marketplace's currency (``USD`` on ``EBAY_GB``, say), and Phase 1 stores a single currency
    per product, so the marketplace wins; a marketplace eBay exposed no currency for falls back
    to the product's own value and then to ``EBAY_DEFAULT_CURRENCY``.
    """
    resolved = settings or get_settings()
    marketplace_currency = resolved.ebay_marketplace_currency
    if marketplace_currency:
        return marketplace_currency
    return str(product.currency or resolved.ebay_default_currency).strip().upper()


def require_description(product: Product) -> str:
    """The listing description, copied verbatim — a blank one can never be published.

    eBay requires a description on the ``InventoryItem`` *and* on the ``Offer``; a blank field
    fails the whole bulk call, so it is caught here as a field-mapped ``422`` instead.
    """
    description = product.description or ""
    if not description.strip():
        raise ValidationAppError(
            "This product has no description, and eBay requires one on every listing.",
            code=MISSING_DESCRIPTION_CODE,
            details={"fields": {"description": "Write a description before publishing."}},
        )
    return description


def require_category_id(product: Product) -> str:
    """The leaf category id, trimmed: eBay rejects a blank or non-numeric ``categoryId``."""
    category_id = str(product.category_id or "").strip()
    if not category_id:
        raise ValidationAppError(
            "This product has no eBay category, and an offer needs a leaf category.",
            code=INVALID_CATEGORY_CODE,
            details={"fields": {"category_id": "Pick a leaf eBay category."}},
        )
    if not category_id.isdigit():
        raise ValidationAppError(
            f"'{category_id}' is not an eBay category id (eBay ids are numeric).",
            code=INVALID_CATEGORY_CODE,
            details={"fields": {"category_id": "Pick a leaf eBay category from the picker."}},
        )
    return category_id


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


def money_to_cents(amount: Any, *, currency: str = "") -> int | None:
    """The inverse of :func:`money_value`: eBay's ``{"value": "12.34"}`` → ``1234``.

    eBay always sends its money as a decimal *string*, so this parses exactly (``Decimal``, not
    ``float``) and rounds to the nearest cent. Anything unparseable is ``None`` — an offer whose
    price eBay did not report must not overwrite a stored price with zero. ``currency`` is
    accepted for symmetry with the payload shape and ignored.
    """
    raw = amount.get("value") if isinstance(amount, Mapping) else amount
    if raw is None:
        return None
    text = str(raw).strip().replace(",", "")
    if not text:
        return None
    try:
        cents = Decimal(text) * 100
    except InvalidOperation:
        return None
    return int(cents.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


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
    "BRAND_ASPECT_NAMES",
    "BRAND_KEY",
    "CONDITION_NOT_LISTED_CODE",
    "DEFAULT_POLICIES_KEY",
    "INVALID_CATEGORY_CODE",
    "MISSING_DESCRIPTION_CODE",
    "MISSING_PRICE_CODE",
    "MISSING_SKU_CODE",
    "MPN_ASPECT_NAMES",
    "MPN_KEY",
    "NO_MPN",
    "POLICIES_UNRESOLVED_CODE",
    "POSTAGE_PRESETS_KEY",
    "POSTAGE_PRESET_UNKNOWN_CODE",
    "ResolvedPolicies",
    "build_inventory_item_payload",
    "build_offer_payload",
    "cached_policy_ids",
    "image_urls",
    "money_value",
    "money_to_cents",
    "normalise_aspects",
    "offer_currency",
    "order_photos_for_listing",
    "policies_for_product",
    "product_policy_override",
    "require_category_id",
    "require_description",
    "require_sku",
    "resolve_brand_and_mpn",
    "resolve_condition",
    "resolve_policies",
    "unknown_preset_error",
    "validate_postage_preset",
]
