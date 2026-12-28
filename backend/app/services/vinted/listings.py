"""Stage 2A: the local listing bridge — Dotb **pending items** and their photos.

What this module does, and what it deliberately does not:

* **It creates a Dotb pending item.** ``POST /items`` gives the item back with
  ``source: dotb`` and ``vinted_id: null`` — no Vinted footprint, no browser extension, no
  channel. That is why the whole module sits behind ``VINTED_WRITE_ENABLED`` alone, with no
  connectivity or channel check anywhere. The UI button is labelled **"Prepare Dotb draft"**
  and never "Publish".
* **It appends photos one at a time** (``POST /items/{id}/photos``, multipart field ``file``),
  in the reviewer's order, capped by ``vinted.listing.max_photos``. The photo set on Dotb is
  **append-only** — there is no photo-delete route — so a photo change after the first push
  means ``DELETE`` the item and create it again, and once ``vinted_id`` is set the photos are
  immutable. Each local file is checked against Dotb's limits (JPEG/PNG/WebP, ≤ 8 MB) before
  the call, and a refusal is a typed :class:`VintedPhotoUploadError`.
* **It never schedules anything.** A Vinted-side draft exists only through
  ``POST /items/{id}/schedule`` with ``publish: false``, which needs a connected bridge and is
  refused by the client until Stage 2B.
* **It keeps the durable evidence**: ``dotb_item_id`` (Dotb accepted the item) and ``vinted_id``
  (Vinted has it) on ``vinted_listings``, plus the exact payload last sent and Dotb's last
  answer (``item_payload`` / ``raw``).

The selling-account lock lives here too: every draft is created on an account the owner opted
in (``vinted_accounts.is_selling`` / ``is_default_selling``, or
``app_settings['vinted.listing'].selling_account_id``). A sync never opts an account in.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import NotFoundError, ValidationAppError
from app.core.logging import get_logger
from app.core.paths import get_data_paths
from app.db.base import utcnow
from app.db.enums import VintedListingSource, VintedListingStatus
from app.models.photo import Photo
from app.models.product import Product
from app.models.vinted import VintedAccount, VintedListing
from app.services import image_service, listing_service, settings_service, vinted_service
from app.services.ebay.mapper import order_photos_for_listing
from app.services.vinted import listing_mapper
from app.services.vinted.base import VintedProvider
from app.services.vinted.errors import (
    VintedError,
    VintedItemInvalidError,
    VintedItemNotEditableError,
    VintedListingExistsError,
    VintedPhotoUploadError,
    VintedSellingAccountMissingError,
    VintedWriteDisabledError,
)

logger = get_logger("vinted.listings")

#: The statuses in which a listing is still a Dotb pending item and therefore editable.
EDITABLE_STATUSES: tuple[VintedListingStatus, ...] = (
    VintedListingStatus.LOCAL,
    VintedListingStatus.PENDING,
)

#: The fields a draft carries; used by both the create and the update paths.
DRAFT_FIELDS: tuple[str, ...] = (
    "product_id",
    "sku_code",
    "title",
    "description",
    "price_cents",
    "currency",
    "catalog_id",
    "brand_id",
    "brand_text",
    "status_id",
    "size_id",
    "package_size_id",
    "color_ids",
    "item_attributes",
    "model",
    "parcel",
    "location",
    "purchase_price_cents",
)


@dataclass(frozen=True, slots=True)
class ListingPage:
    """One page of ``vinted_listings`` rows plus the total matching the filters."""

    items: tuple[VintedListing, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class PushOutcome:
    """What one "Prepare Dotb draft" press did (and how many Dotb calls it spent)."""

    listing: VintedListing
    dotb_item_id: str | None
    created: bool
    photos_uploaded: int
    photos_total: int
    dotb_calls: int
    warnings: tuple[str, ...] = field(default_factory=tuple)


# --------------------------------------------------------------------------- #
# settings + the selling-account lock
# --------------------------------------------------------------------------- #
def listing_settings(db: Session, settings: Settings | None = None) -> dict[str, Any]:
    """The stored ``vinted.listing`` document merged over the seeded defaults."""
    del settings  # kept for symmetry with the other service entry points
    merged = vinted_service.default_vinted_listing()
    stored = settings_service.get_value(db, vinted_service.VINTED_LISTING_KEY, {})
    if isinstance(stored, Mapping):
        for key, value in stored.items():
            if key in merged and value is not None:
                merged[key] = value
        # ``None`` is a meaningful value for the explicit-pick keys (means "not picked").
        for key in ("selling_account_id", "default_catalog_id", "default_status_id"):
            if key in stored and stored[key] is None:
                merged[key] = None
    return merged


def save_listing_settings(db: Session, changes: Mapping[str, Any]) -> dict[str, Any]:
    """Merge ``changes`` into ``vinted.listing`` (unknown keys are dropped, blanks cleared)."""
    current = listing_settings(db)
    for key, value in changes.items():
        if key not in current:
            continue
        if isinstance(value, str):
            current[key] = value.strip() or None
        else:
            current[key] = value
    if current.get("country"):
        current["country"] = listing_mapper.normalise_country(current["country"])
    if current.get("publish_timezone"):
        zone = str(current["publish_timezone"])
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValidationAppError(
                f"Unknown publish_timezone {zone!r} — use an IANA name like Europe/London."
            ) from exc
    settings_service.set_value(
        db,
        vinted_service.VINTED_LISTING_KEY,
        current,
        description=vinted_service.VINTED_LISTING_DESCRIPTION,
    )
    db.flush()
    return current


def selling_accounts(db: Session) -> list[VintedAccount]:
    """Every mirrored account, the default selling account first (for the picker)."""
    return list(
        db.scalars(
            select(VintedAccount).order_by(
                VintedAccount.is_default_selling.desc(),
                VintedAccount.is_selling.desc(),
                VintedAccount.login,
                VintedAccount.id,
            )
        )
    )


def resolve_selling_account(
    db: Session,
    settings: Settings | None = None,
    *,
    dotb_account_id: str | None = None,
) -> VintedAccount:
    """The account a draft is created on, or a 409 (the **selling-account lock**).

    Order: an explicit ``dotb_account_id`` → ``app_settings['vinted.listing'].selling_account_id``
    → the account flagged ``is_default_selling`` → the single account flagged ``is_selling``.
    A sync never sets any of those flags, so nothing can be published by accident.
    """
    wanted = (dotb_account_id or "").strip()
    if wanted:
        account = db.scalar(
            select(VintedAccount).where(VintedAccount.dotb_account_id == wanted)
        )
        if account is not None:
            return account
    document = listing_settings(db, settings)
    configured = (document.get("selling_account_id") or "").strip()
    if configured:
        account = db.scalar(
            select(VintedAccount).where(VintedAccount.dotb_account_id == configured)
        )
        if account is not None:
            return account
    default = db.scalar(
        select(VintedAccount)
        .where(VintedAccount.is_default_selling.is_(True))
        .order_by(VintedAccount.id)
    )
    if default is not None:
        return default
    flagged = list(
        db.scalars(
            select(VintedAccount)
            .where(VintedAccount.is_selling.is_(True))
            .order_by(VintedAccount.id)
            .limit(2)
        )
    )
    if len(flagged) == 1:
        return flagged[0]
    raise VintedSellingAccountMissingError()


def set_selling_account(
    db: Session,
    dotb_account_id: str,
    *,
    is_selling: bool = True,
    is_default: bool = True,
) -> VintedAccount:
    """Opt an account in (or out) as a selling account — the only writer of those flags."""
    account = db.scalar(
        select(VintedAccount).where(VintedAccount.dotb_account_id == dotb_account_id)
    )
    if account is None:
        raise NotFoundError(f"Unknown Vinted account {dotb_account_id!r}")
    others = list(
        db.scalars(select(VintedAccount).where(VintedAccount.dotb_account_id != dotb_account_id))
    )
    account.is_selling = bool(is_selling)
    if is_selling and is_default:
        for other in others:
            other.is_default_selling = False
        account.is_default_selling = True
    elif not is_selling:
        account.is_default_selling = False
    document = listing_settings(db)
    document["selling_account_id"] = account.dotb_account_id if is_selling else None
    settings_service.set_value(
        db,
        vinted_service.VINTED_LISTING_KEY,
        document,
        description=vinted_service.VINTED_LISTING_DESCRIPTION,
    )
    db.flush()
    return account


# --------------------------------------------------------------------------- #
# reads (0 Dotb calls)
# --------------------------------------------------------------------------- #
def list_listings(
    db: Session,
    *,
    status: VintedListingStatus | None = None,
    product_id: int | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> ListingPage:
    """One page of listing rows, newest activity first, with the filters the tab offers."""
    conditions = []
    if status is not None:
        conditions.append(VintedListing.status == status)
    if product_id is not None:
        conditions.append(VintedListing.product_id == product_id)
    term = (q or "").strip()
    if term:
        pattern = f"%{term.lower()}%"
        conditions.append(
            or_(
                func.lower(VintedListing.title).like(pattern),
                func.lower(VintedListing.sku_code).like(pattern),
                func.lower(VintedListing.dotb_item_id).like(pattern),
                func.lower(VintedListing.brand_text).like(pattern),
            )
        )
    bounded_limit = max(1, min(int(limit), 200))
    bounded_offset = max(0, int(offset))
    total = int(
        db.scalar(select(func.count()).select_from(VintedListing).where(*conditions)) or 0
    )
    rows = list(
        db.scalars(
            select(VintedListing)
            .where(*conditions)
            .order_by(VintedListing.updated_at.desc(), VintedListing.id.desc())
            .limit(bounded_limit)
            .offset(bounded_offset)
        )
    )
    return ListingPage(
        items=tuple(rows), total=total, limit=bounded_limit, offset=bounded_offset
    )


def get_listing(db: Session, listing_id: int) -> VintedListing:
    """One listing row by id (404 when it does not exist)."""
    listing = db.get(VintedListing, listing_id)
    if listing is None:
        raise NotFoundError(f"Vinted listing {listing_id} not found")
    return listing


def editable(listing: VintedListing) -> bool:
    """``True`` while the row is still a Dotb pending item (no ``vinted_id``, no schedule)."""
    return (
        listing.status in EDITABLE_STATUSES
        and listing.vinted_id is None
        and listing.schedule_id is None
    )


def _require_editable(listing: VintedListing) -> None:
    if listing.vinted_id is not None:
        raise VintedItemNotEditableError(
            "This listing is already on Vinted (vinted_id is set) — Dotb cannot edit it.",
            reason="pushed_to_vinted",
            details={"listing_id": listing.id, "vinted_id": listing.vinted_id},
        )
    if listing.schedule_id is not None:
        raise VintedItemNotEditableError(
            "This listing is queued in a publish schedule — cancel the schedule first.",
            reason="scheduled",
            details={"listing_id": listing.id, "schedule_id": listing.schedule_id},
        )
    if listing.status not in EDITABLE_STATUSES:
        raise VintedItemNotEditableError(
            f"A listing with status {listing.status.value} can no longer be changed.",
            reason="status",
            details={"listing_id": listing.id, "status": listing.status.value},
        )


# --------------------------------------------------------------------------- #
# local draft writes (still 0 Dotb calls)
# --------------------------------------------------------------------------- #
def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _optional_text(value: Any, *, limit: int | None = None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:limit] if limit else text


def _apply_draft_fields(
    listing: VintedListing, data: Mapping[str, Any], doc: Mapping[str, Any]
) -> None:
    """Copy the supplied fields onto the row, validating the ones Vinted constrains.

    A **local** draft may be incomplete (that is what ``LOCAL`` means); the strict checks that
    make a full ``POST /items`` body happen in :func:`build_payload` on the push. What is
    always enforced here is anything that would be invalid even locally: an all-caps title, an
    over-long description, a negative price, a parcel Vinted would refuse.
    """
    if "title" in data:
        raw = _optional_text(data.get("title"))
        listing.title = (
            listing_mapper.validate_title(raw, max_chars=int(doc.get("title_max_chars") or 100))
            if raw
            else None
        )
    if "description" in data:
        raw = _optional_text(data.get("description"))
        listing.description = (
            listing_mapper.validate_description(
                raw, max_chars=int(doc.get("description_max_chars") or 2000)
            )
            if raw
            else None
        )
    if "price_cents" in data:
        value = data.get("price_cents")
        cents = int(value) if value not in (None, "") else None
        if cents is not None and cents < 0:
            raise VintedItemInvalidError("The Vinted price cannot be negative.", field="price")
        listing.price_cents = cents
    elif "price" in data:
        listing.price_cents = listing_mapper.price_cents_from_decimal(data.get("price"))
    if "currency" in data:
        listing.currency = _optional_text(data.get("currency"), limit=8)
        if listing.currency:
            listing.currency = listing.currency.upper()
    for field_name in ("catalog_id", "brand_id", "status_id", "size_id", "package_size_id"):
        if field_name in data:
            setattr(listing, field_name, _optional_int(data.get(field_name)))
    if "brand_text" in data:
        listing.brand_text = _optional_text(data.get("brand_text"), limit=120)
    if "color_ids" in data:
        listing.color_ids = listing_mapper.clamp_color_ids(data.get("color_ids")) or None
    if "item_attributes" in data:
        listing.item_attributes = (
            listing_mapper.normalise_attributes(data.get("item_attributes")) or None
        )
    if "parcel" in data:
        listing.parcel = listing_mapper.validate_parcel(data.get("parcel"))
    if "model" in data:
        raw_model = data.get("model")
        listing.model = dict(raw_model) if isinstance(raw_model, Mapping) and raw_model else None
    if "location" in data:
        listing.location = _optional_text(data.get("location"), limit=64)
    if "sku_code" in data:
        listing.sku_code = _optional_text(data.get("sku_code"), limit=64)
    if "purchase_price_cents" in data:
        value = data.get("purchase_price_cents")
        cents = int(value) if value not in (None, "") else None
        if cents is not None and cents < 0:
            raise VintedItemInvalidError(
                "The purchase price cannot be negative.", field="purchase_price"
            )
        listing.purchase_price_cents = cents
    if "product_id" in data:
        listing.product_id = _optional_int(data.get("product_id"))


def _prefill_from_product(db: Session, listing: VintedListing, doc: Mapping[str, Any]) -> None:
    """Fill the still-empty draft fields from the linked product (never overwrites input)."""
    if listing.product_id is None:
        return
    product = db.get(Product, listing.product_id)
    if product is None:
        return
    if not listing.sku_code:
        listing.sku_code = product.sku_code
    if not listing.currency:
        listing.currency = product.currency or listing_mapper.currency_for_country(
            doc.get("country")
        )
    if listing.price_cents is None and product.price_cents is not None:
        listing.price_cents = product.price_cents
    if listing.purchase_price_cents is None and product.cost_cents is not None:
        listing.purchase_price_cents = product.cost_cents
    if not listing.location and product.storage_bin:
        listing.location = product.storage_bin
    if not listing.title and product.title:
        limit = int(doc.get("title_max_chars") or 100)
        listing.title = " ".join(product.title.split())[:limit]
    if not listing.description and product.description:
        limit = int(doc.get("description_max_chars") or 2000)
        listing.description = product.description.strip()[:limit]
    if not listing.brand_text and product.brand:
        listing.brand_text = product.brand


def create_listing(
    db: Session, data: Mapping[str, Any], *, settings: Settings | None = None
) -> VintedListing:
    """Create a **local** draft row (``status = LOCAL``, 0 Dotb calls).

    A product can only have one row: a second ``POST /vinted/listings`` for the same product
    answers ``409 VINTED_LISTING_EXISTS`` with the existing id, so the UI can open it instead.
    """
    doc = listing_settings(db, settings)
    product_id = _optional_int(data.get("product_id"))
    if product_id is not None:
        existing = db.scalar(
            select(VintedListing).where(VintedListing.product_id == product_id)
        )
        if existing is not None:
            raise VintedListingExistsError(existing.id, dotb_item_id=existing.dotb_item_id)
    listing = VintedListing(
        source=VintedListingSource.LOCAL,
        status=VintedListingStatus.LOCAL,
        currency=listing_mapper.currency_for_country(doc.get("country")),
    )
    _apply_draft_fields(listing, data, doc)
    _prefill_from_product(db, listing, doc)
    if not listing.currency:
        listing.currency = listing_mapper.currency_for_country(doc.get("country"))
    db.add(listing)
    db.flush()
    return listing


def update_listing(
    db: Session,
    listing: VintedListing,
    data: Mapping[str, Any],
    *,
    settings: Settings | None = None,
) -> VintedListing:
    """Patch the local draft (still 0 Dotb calls — the push sends the change to Dotb)."""
    _require_editable(listing)
    doc = listing_settings(db, settings)
    _apply_draft_fields(listing, data, doc)
    listing.last_error = None
    db.flush()
    return listing


# --------------------------------------------------------------------------- #
# photos (the one place a local file is uploaded)
# --------------------------------------------------------------------------- #
def listing_photos(
    db: Session, listing: VintedListing, doc: Mapping[str, Any] | None = None
) -> list[Photo]:
    """The photos this listing sends, in the reviewer's order, capped at ``max_photos``.

    The cap is ``vinted.listing.max_photos`` (20, Dotb's own limit) — deliberately *not* eBay's
    twelve. The source is the product's active, non-label photos, so a reorder or a re-crop in
    the reviewer shows up here too (and changes :func:`photo_fingerprint`).
    """
    if listing.product_id is None:
        return []
    product = db.get(Product, listing.product_id)
    if product is None:
        return []
    document = doc if doc is not None else vinted_service.default_vinted_listing()
    cap = max(1, int(document.get("max_photos") or 20))
    return order_photos_for_listing(listing_service.active_photos(db, product))[:cap]


def photo_sources(
    db: Session, listing: VintedListing, doc: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """What the editor shows: the ordered photos with their upload state (no file reads)."""
    photos = listing_photos(db, listing, doc)
    synced = int(listing.photos_synced or 0)
    return [
        {
            "photo_id": photo.id,
            "filename": photo.filename,
            "sort_index": index,
            "uploaded": index < synced,
            "missing_on_disk": not _photo_file(photo).is_file(),
        }
        for index, photo in enumerate(photos)
    ]


def _photo_file(photo: Photo) -> Path:
    """The processed JPEG actually uploaded (the reviewer's edit is what users see)."""
    return image_service.processed_file(get_data_paths(), photo.stored_path)


def upload_missing_photos(
    db: Session,
    listing: VintedListing,
    *,
    client: VintedProvider,
    settings: Settings | None = None,
) -> tuple[int, int]:
    """Append every photo Dotb does not have yet; returns ``(uploaded, total)``.

    The photo set on Dotb is **append-only** (no delete route), so this only ever adds the
    photos after the count already accepted. Each file is checked *before* the call — JPEG,
    PNG or WebP and at most 8 MB — and any refusal raises :class:`VintedPhotoUploadError`
    with the photo id and the reason, so the UI can say which file is the problem.
    """
    if not listing.dotb_item_id:
        raise VintedItemInvalidError(
            "Prepare the Dotb draft before uploading photos — there is no item id yet.",
            field="dotb_item_id",
        )
    doc = listing_settings(db, settings)
    photos = listing_photos(db, listing, doc)
    already = max(0, int(listing.photos_synced or 0))
    uploaded = 0
    for photo in photos[already:]:
        path = _photo_file(photo)
        if not path.is_file():
            raise VintedPhotoUploadError(
                f"Photo {photo.id} is missing from disk ({photo.stored_path}).",
                photo_id=photo.id,
                reason="missing_file",
                details={"filename": photo.filename},
            )
        filename = photo.filename or path.name
        content_type = listing_mapper.photo_content_type(filename)
        content = path.read_bytes()
        listing_mapper.check_photo_bytes(photo.id, filename, len(content))
        item = client.upload_item_photo(
            listing.dotb_item_id,
            filename=filename,
            content=content,
            content_type=content_type,
        )
        _absorb_item(listing, item)
        uploaded += 1
    listing.photos_fingerprint = listing_mapper.photo_fingerprint(photos)
    db.flush()
    return uploaded, len(photos)


# --------------------------------------------------------------------------- #
# the push: "Prepare Dotb draft"
# --------------------------------------------------------------------------- #
def dotb_calls(client: VintedProvider) -> int:
    """How many HTTP calls the client has made (0 when a test double does not count)."""
    calls = getattr(client, "calls", None)
    if isinstance(calls, int):
        return calls
    if isinstance(calls, (list, tuple)):
        return len(calls)
    return 0


def build_payload(
    db: Session, listing: VintedListing, *, settings: Settings | None = None
) -> dict[str, Any]:
    """The exact ``POST /items`` / ``PATCH /items/{id}`` body for this row (no network).

    This is the strict step: the title, description, price, catalog and account must all be
    present, because this is what Dotb is about to validate anyway. The selling-account lock is
    resolved here too, so "no account opted in" fails before any call is made.
    """
    doc = listing_settings(db, settings)
    account = resolve_selling_account(db, settings, dotb_account_id=listing.dotb_account_id)
    return listing_mapper.build_item_payload(
        dotb_account_id=account.dotb_account_id,
        title=listing.title or "",
        description=listing.description or "",
        price_cents=listing.price_cents,
        currency=listing.currency
        or listing_mapper.currency_for_country(doc.get("country")),
        catalog_id=listing.catalog_id or _optional_int(doc.get("default_catalog_id")),
        brand_id=listing.brand_id,
        brand=listing.brand_text,
        color_ids=listing.color_ids,
        size_id=listing.size_id,
        status_id=listing.status_id or _optional_int(doc.get("default_status_id")),
        package_size_id=listing.package_size_id
        or _optional_int(doc.get("default_package_size_id")),
        item_attributes=listing.item_attributes,
        model=listing.model,
        parcel=listing.parcel,
        sku=listing.sku_code,
        location=listing.location,
        purchase_price_cents=listing.purchase_price_cents,
        title_max_chars=int(doc.get("title_max_chars") or 100),
        description_max_chars=int(doc.get("description_max_chars") or 2000),
    )


def preview_payload(
    db: Session, listing: VintedListing, *, settings: Settings | None = None
) -> dict[str, Any]:
    """What would be sent right now — the editor's "Preview payload" (0 Dotb calls)."""
    return build_payload(db, listing, settings=settings)


def _absorb_item(listing: VintedListing, item: Mapping[str, Any] | None) -> None:
    """Copy the identities, the status and the photos out of a Dotb item (never a token)."""
    if not isinstance(item, Mapping):
        return
    dotb_item_id = item.get("id") or item.get("item_id")
    if dotb_item_id:
        listing.dotb_item_id = str(dotb_item_id)
    item_status = item.get("status")
    if isinstance(item_status, str) and item_status:
        listing.dotb_item_status = item_status
    vinted_status = item.get("vinted_status")
    if isinstance(vinted_status, str) and vinted_status:
        listing.vinted_status = vinted_status
    vinted_id = item.get("vinted_id")
    if vinted_id:
        try:
            listing.vinted_id = int(vinted_id)
        except (TypeError, ValueError):
            pass
        else:
            listing.status = VintedListingStatus.LIVE
            listing.published_at = listing.published_at or utcnow()
    photos = item.get("photos")
    if isinstance(photos, Sequence) and not isinstance(photos, (str, bytes)):
        rows = [dict(row) for row in photos if isinstance(row, Mapping)]
        listing.dotb_photos = rows
        listing.photos_synced = max(int(listing.photos_synced or 0), len(rows))
    listing.raw = dict(item)
    listing.last_synced_at = utcnow()


def push_draft(
    db: Session,
    listing: VintedListing,
    *,
    client: VintedProvider,
    settings: Settings | None = None,
    upload_photos: bool = True,
) -> PushOutcome:
    """Create (or refresh) the **Dotb pending item** for this row — the 2A write.

    One ``POST /items`` the first time, one ``PATCH /items/{id}`` after that, then one
    ``POST /items/{id}/photos`` per photo Dotb does not have yet. No ``schedule``, no
    ``publish``: the item comes back with ``vinted_id: null`` and stays a Dotb draft.

    The item id is committed as soon as Dotb answers, so a photo refused half way (too large,
    wrong format) never loses the identity of the item that does exist.
    """
    _require_editable(listing)
    doc = listing_settings(db, settings)
    account = resolve_selling_account(db, settings, dotb_account_id=listing.dotb_account_id)
    payload = build_payload(db, listing, settings=settings)
    calls_before = dotb_calls(client)
    created = not listing.dotb_item_id
    listing.item_payload = payload
    listing.attempts = int(listing.attempts or 0) + 1
    try:
        if created:
            item = client.create_item(payload)
        else:
            item = client.update_item(str(listing.dotb_item_id), payload)
    except VintedWriteDisabledError:
        # A shut env gate is configuration, not Dotb's answer about this listing: re-raise
        # before the handler below so it never dirties ``last_error`` on the row.
        raise
    except VintedError as exc:
        listing.last_error = str(exc)
        # Committed, not flushed: the request session closes without committing on an error,
        # and the reason Dotb refused the push has to survive for the UI to show it.
        db.commit()
        raise
    listing.account_id = account.id
    listing.dotb_account_id = account.dotb_account_id
    _absorb_item(listing, item)
    if listing.vinted_id is None:
        listing.status = VintedListingStatus.PENDING
    listing.last_error = None
    db.commit()

    uploaded = 0
    total = len(listing_photos(db, listing, doc))
    if upload_photos and total:
        try:
            uploaded, total = upload_missing_photos(
                db, listing, client=client, settings=settings
            )
        except VintedWriteDisabledError:
            raise
        except VintedError as exc:
            listing.last_error = str(exc)
            db.commit()
            raise
    listing.last_error = None
    db.commit()
    return PushOutcome(
        listing=listing,
        dotb_item_id=listing.dotb_item_id,
        created=created,
        photos_uploaded=uploaded,
        photos_total=total,
        dotb_calls=dotb_calls(client) - calls_before,
    )


def delete_listing(
    db: Session,
    listing: VintedListing,
    *,
    client: VintedProvider | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Delete the row — deleting the Dotb pending item first when one exists.

    The order matters: a row with a ``dotb_item_id`` must not be dropped while the item is
    still in Dotb's pending list (the next push would create a duplicate). When there is no
    ``dotb_item_id`` the delete is purely local and spends no call. A listing that already has
    a ``vinted_id`` is refused: Dotb's ``DELETE /items/{id}`` only handles pending items.
    """
    del settings  # the client already carries the write gate
    if listing.vinted_id is not None:
        raise VintedItemNotEditableError(
            "This listing is already on Vinted — deleting the local row would orphan it.",
            reason="pushed_to_vinted",
            details={"listing_id": listing.id, "vinted_id": listing.vinted_id},
        )
    if listing.schedule_id is not None:
        raise VintedItemNotEditableError(
            "This listing is queued in a publish schedule — cancel the schedule first.",
            reason="scheduled",
            details={"listing_id": listing.id, "schedule_id": listing.schedule_id},
        )
    deleted_on_dotb = False
    calls_before = dotb_calls(client) if client is not None else 0
    if listing.dotb_item_id and client is not None:
        client.delete_item(str(listing.dotb_item_id))
        deleted_on_dotb = True
    listing_id = listing.id
    dotb_item_id = listing.dotb_item_id
    db.delete(listing)
    db.commit()
    return {
        "listing_id": listing_id,
        "dotb_item_id": dotb_item_id,
        "deleted_on_dotb": deleted_on_dotb,
        "dotb_calls": (dotb_calls(client) - calls_before) if client is not None else 0,
    }


__all__ = [
    "DRAFT_FIELDS",
    "EDITABLE_STATUSES",
    "ListingPage",
    "PushOutcome",
    "build_payload",
    "create_listing",
    "delete_listing",
    "dotb_calls",
    "editable",
    "get_listing",
    "list_listings",
    "listing_photos",
    "listing_settings",
    "photo_sources",
    "preview_payload",
    "push_draft",
    "resolve_selling_account",
    "save_listing_settings",
    "selling_accounts",
    "set_selling_account",
    "update_listing",
    "upload_missing_photos",
]
