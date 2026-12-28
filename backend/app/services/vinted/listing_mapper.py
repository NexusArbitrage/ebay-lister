"""Pure mapping for the Stage 2A Dotb item drafts — no HTTP, no database, no clock.

Everything here is a rule the Dotb Public REST API v1 publishes for ``POST /items``, kept in
one testable place so the service layer reads like prose:

* **title** 5–100 chars with **at most 6 non-title-case capitals** — the check refuses a title
  Dotb would answer 422 for, before the call is made (Dotb stays the authority);
* **description** 5–2000 chars;
* **price** is a **decimal string** (``"29.90"``), never a float — the row stores integer cents;
* **currency** is ISO 4217 (``GBP`` for the UK), and the **country** sent to the taxonomy
  routes is ``GB``: the live ``vinted_accounts.country`` rows say ``UK``, which Dotb does not
  know as an ISO country, so :func:`normalise_country` maps it;
* **brand**: ``brand_id`` wins over the free-text ``brand``, and ``brand_id=1`` is Vinted's
  "no brand" (the editor sends it when the owner picks "No brand");
* **photos**: JPEG / PNG / WebP, one file per call, **≤ 8 MB** (Dotb's documented limit);
* **parcel**: longest side ≤ 100 cm, h+l+w ≤ 250 cm, weight < 31 kg — Vinted's shipping limits.

The photo set on Dotb is **append-only** (there is no photo-delete route), which is why
:func:`photo_fingerprint` exists: the ordered ``id:revision`` list is what tells a re-push
whether the local photo set still matches what Dotb already holds.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from app.services.vinted.errors import VintedItemInvalidError, VintedPhotoUploadError

#: ``brand_id`` Vinted uses for "no brand" (Dotb documents the special id ``1``).
NO_BRAND_ID = 1

#: Dotb's documented field limits (``POST /items``).
TITLE_MIN_CHARS = 5
TITLE_MAX_CHARS = 100
DESCRIPTION_MIN_CHARS = 5
DESCRIPTION_MAX_CHARS = 2000
#: At most this many capitals beyond the title-case ones (``POST /items``: "max 6").
MAX_NON_TITLE_CAPITALS = 6

#: ``color_ids`` accepts at most two Vinted colors.
MAX_COLOR_IDS = 2

#: Vinted's parcel limits (also returned per catalog as ``parcel_measurements.limits``).
PARCEL_MAX_SIDE_CM = 100
PARCEL_MAX_SIDES_SUM_CM = 250
PARCEL_WEIGHT_UNDER_KG = 31

#: Photo limits for ``POST /items/{id}/photos`` (JPEG / PNG / WebP, ~8 MB).
MAX_PHOTO_BYTES = 8 * 1024 * 1024
ALLOWED_PHOTO_CONTENT_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

#: Dotb's taxonomy routes expect ISO 3166-1 alpha-2; the mirrored rows say ``UK``.
COUNTRY_ALIASES: dict[str, str] = {"UK": "GB"}

#: Currency a country sells in (``products.currency`` wins when it is set).
COUNTRY_CURRENCY: dict[str, str] = {"GB": "GBP"}


def normalise_country(code: str | None) -> str | None:
    """The ISO country Dotb's taxonomy routes expect (``"UK"`` → ``"GB"``)."""
    if code is None:
        return None
    cleaned = code.strip().upper()
    if not cleaned:
        return None
    return COUNTRY_ALIASES.get(cleaned, cleaned)


def currency_for_country(country: str | None, *, fallback: str = "GBP") -> str:
    """The currency to send for a country (``GB``/``UK`` → ``GBP``), upper-cased."""
    resolved = normalise_country(country)
    if resolved and resolved in COUNTRY_CURRENCY:
        return COUNTRY_CURRENCY[resolved]
    return (fallback or "GBP").strip().upper() or "GBP"


def count_non_title_capitals(title: str) -> int:
    """Capitals that are **not** a word's first letter — Vinted's "max 6" rule.

    ``"Vintage denim jacket"`` counts 0 (each capital starts its word); ``"VINTAGE DENIM
    JACKET"`` counts 15; ``"Levi's 501 jeans"`` counts 0. A word's first letter may be a
    capital; everything after it may not.
    """
    count = 0
    at_word_start = True
    for character in title:
        if character.isalpha():
            if character.isupper() and not at_word_start:
                count += 1
            at_word_start = False
        else:
            at_word_start = True
    return count


def validate_title(raw: str, *, max_chars: int = TITLE_MAX_CHARS) -> str:
    """Collapse whitespace and enforce Dotb's title rules (raises a 422 app error)."""
    title = " ".join((raw or "").split())
    if len(title) < TITLE_MIN_CHARS:
        raise VintedItemInvalidError(
            f"The Vinted title must be at least {TITLE_MIN_CHARS} characters.",
            field="title",
        )
    if len(title) > max_chars:
        raise VintedItemInvalidError(
            f"The Vinted title must be at most {max_chars} characters (it is {len(title)}).",
            field="title",
        )
    capitals = count_non_title_capitals(title)
    if capitals > MAX_NON_TITLE_CAPITALS:
        raise VintedItemInvalidError(
            "The Vinted title has too many capitals: use normal title case, at most "
            f"{MAX_NON_TITLE_CAPITALS} extra capital letters (this one has {capitals}).",
            field="title",
        )
    return title


def validate_description(raw: str, *, max_chars: int = DESCRIPTION_MAX_CHARS) -> str:
    """Trim the description and enforce Dotb's 5–2000 character rule."""
    description = (raw or "").strip()
    if len(description) < DESCRIPTION_MIN_CHARS:
        raise VintedItemInvalidError(
            f"The Vinted description must be at least {DESCRIPTION_MIN_CHARS} characters.",
            field="description",
        )
    if len(description) > max_chars:
        raise VintedItemInvalidError(
            "The Vinted description must be at most "
            f"{max_chars} characters (it is {len(description)}).",
            field="description",
        )
    return description


def price_to_decimal(price_cents: int | None) -> str:
    """Integer cents as the **decimal string** Dotb wants (``2990`` → ``"29.90"``)."""
    if price_cents is None:
        raise VintedItemInvalidError("A Vinted price is required.", field="price")
    if int(price_cents) <= 0:
        raise VintedItemInvalidError("The Vinted price must be greater than zero.", field="price")
    cents = int(price_cents)
    return f"{cents // 100}.{cents % 100:02d}"


def price_cents_from_decimal(raw: str | int | float | None) -> int:
    """Parse a decimal string back to cents (``"29.90"`` → ``2990``) — Dotb's wire shape."""
    if raw is None or raw == "":
        raise VintedItemInvalidError("A Vinted price is required.", field="price")
    text = str(raw).strip()
    whole, _, fraction = text.partition(".")
    try:
        pounds = int(whole or "0")
        pence = int((fraction + "00")[:2]) if fraction else 0
    except ValueError as exc:  # pragma: no cover - defensive, Dotb sends digits
        raise VintedItemInvalidError(
            f"The Dotb price {raw!r} is not a decimal string.", field="price"
        ) from exc
    if pounds < 0:
        raise VintedItemInvalidError("The Vinted price cannot be negative.", field="price")
    return pounds * 100 + pence


def photo_content_type(filename: str) -> str:
    """The multipart content type for a photo file name (raises on anything Dotb rejects)."""
    suffix = Path(filename or "").suffix.lower()
    content_type = ALLOWED_PHOTO_CONTENT_TYPES.get(suffix)
    if content_type is None:
        raise VintedPhotoUploadError(
            f"Dotb only accepts JPEG, PNG or WebP photos — {filename!r} is not one of them.",
            reason="unsupported_type",
            details={"filename": filename},
        )
    return content_type


def check_photo_bytes(photo_id: int, filename: str, size_bytes: int) -> None:
    """Refuse a photo Dotb would reject for its size (**≤ 8 MB**)."""
    if size_bytes <= 0:
        raise VintedPhotoUploadError(
            f"Photo {photo_id} is empty, so there is nothing to upload.",
            photo_id=photo_id,
            reason="empty_file",
            details={"filename": filename},
        )
    if size_bytes > MAX_PHOTO_BYTES:
        megabytes = size_bytes / (1024 * 1024)
        raise VintedPhotoUploadError(
            f"Photo {photo_id} is {megabytes:.1f} MB — Dotb accepts at most 8 MB per photo. "
            "Re-crop or shrink it first.",
            photo_id=photo_id,
            reason="too_large",
            details={"filename": filename, "size_bytes": size_bytes},
        )


def photo_fingerprint(photos: Iterable[Any]) -> str:
    """SHA-1 of the ordered ``photo.id:revision`` list (the append-only photo set's identity)."""
    parts = [
        f"{getattr(photo, 'id', 0)}:{int(getattr(photo, 'revision', 0) or 0)}" for photo in photos
    ]
    return hashlib.sha1(",".join(parts).encode("utf-8")).hexdigest()


def clamp_color_ids(raw: Iterable[Any] | None) -> list[int]:
    """At most two Vinted color ids, as integers (Dotb refuses a third)."""
    ids: list[int] = []
    for value in raw or ():
        try:
            color_id = int(value)
        except (TypeError, ValueError):
            continue
        if color_id > 0 and color_id not in ids:
            ids.append(color_id)
    return ids[:MAX_COLOR_IDS]


def normalise_attributes(raw: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """``item_attributes`` in the shape Dotb documents: ``[{"code": …, "ids": [int, …]}]``.

    Blank codes and entries with no ids are dropped; on ``PATCH`` Dotb replaces the stored
    array whole, so a dropped entry really is removed.
    """
    attributes: list[dict[str, Any]] = []
    for row in raw or ():
        if not isinstance(row, Mapping):
            continue
        code = str(row.get("code") or "").strip()
        if not code:
            continue
        ids: list[int] = []
        for value in row.get("ids") or ():
            try:
                option_id = int(value)
            except (TypeError, ValueError):
                continue
            if option_id > 0 and option_id not in ids:
                ids.append(option_id)
        if ids:
            attributes.append({"code": code, "ids": ids})
    return attributes


def default_package_size_id(options: Mapping[str, Any] | None) -> int | None:
    """The catalog's ``standard: true`` package size — the documented default pick."""
    sizes = options.get("package_sizes") if isinstance(options, Mapping) else None
    if not isinstance(sizes, Sequence):
        return None
    rows = [row for row in sizes if isinstance(row, Mapping)]
    for row in rows:
        if row.get("standard") is True and row.get("id") is not None:
            return int(row["id"])
    for row in rows:
        if row.get("id") is not None:
            return int(row["id"])
    return None


def validate_parcel(parcel: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Check the measured parcel against Vinted's shipping limits (raises a 422 app error)."""
    if not isinstance(parcel, Mapping):
        return None
    dimensions = parcel.get("dimensions")
    if not isinstance(dimensions, Mapping):
        raise VintedItemInvalidError(
            "A measured parcel needs dimensions {height, length, width} in cm.", field="parcel"
        )
    sides: dict[str, float] = {}
    for key in ("height", "length", "width"):
        try:
            sides[key] = float(dimensions.get(key))  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise VintedItemInvalidError(
                f"The parcel's {key} must be a number of centimetres.", field="parcel"
            ) from exc
        if sides[key] <= 0:
            raise VintedItemInvalidError(
                f"The parcel's {key} must be greater than zero.", field="parcel"
            )
    try:
        weight = float(parcel.get("weight"))  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise VintedItemInvalidError(
            "The parcel's weight must be a number of kilograms.", field="parcel"
        ) from exc
    if max(sides.values()) > PARCEL_MAX_SIDE_CM:
        raise VintedItemInvalidError(
            f"Vinted refuses a parcel whose longest side is over {PARCEL_MAX_SIDE_CM} cm.",
            field="parcel",
        )
    if sum(sides.values()) > PARCEL_MAX_SIDES_SUM_CM:
        raise VintedItemInvalidError(
            "Vinted refuses a parcel whose height + length + width is over "
            f"{PARCEL_MAX_SIDES_SUM_CM} cm.",
            field="parcel",
        )
    if weight <= 0 or weight >= PARCEL_WEIGHT_UNDER_KG:
        raise VintedItemInvalidError(
            f"Vinted refuses a parcel weighing {PARCEL_WEIGHT_UNDER_KG} kg or more.",
            field="parcel",
        )
    return {"dimensions": sides, "weight": weight}


def build_item_payload(
    *,
    dotb_account_id: str,
    title: str,
    description: str,
    price_cents: int | None,
    currency: str,
    catalog_id: int | None,
    brand_id: int | None = None,
    brand: str | None = None,
    color_ids: Iterable[Any] | None = None,
    size_id: int | None = None,
    status_id: int | None = None,
    package_size_id: int | None = None,
    item_attributes: Iterable[Mapping[str, Any]] | None = None,
    model: Mapping[str, Any] | None = None,
    parcel: Mapping[str, Any] | None = None,
    isbn: str | None = None,
    is_unisex: bool | None = None,
    disposal_conditions: bool | None = None,
    video_game_rating_id: int | None = None,
    sku: str | None = None,
    location: str | None = None,
    purchase_price_cents: int | None = None,
    title_max_chars: int = TITLE_MAX_CHARS,
    description_max_chars: int = DESCRIPTION_MAX_CHARS,
) -> dict[str, Any]:
    """The ``POST /items`` body, validated: required fields present, nothing empty sent."""
    account = (dotb_account_id or "").strip()
    if not account:
        raise VintedItemInvalidError(
            "Pick the Vinted account this draft belongs to.", field="vinted_account_id"
        )
    if catalog_id is None or int(catalog_id) <= 0:
        raise VintedItemInvalidError(
            "Pick a Vinted catalog (category) for this draft.", field="catalog_id"
        )
    payload: dict[str, Any] = {
        "vinted_account_id": account,
        "title": validate_title(title, max_chars=title_max_chars),
        "description": validate_description(description, max_chars=description_max_chars),
        "price": price_to_decimal(price_cents),
        "currency": (currency or "GBP").strip().upper(),
        "catalog_id": int(catalog_id),
    }
    optional: dict[str, Any] = {
        "brand_id": brand_id,
        "brand": (brand or "").strip() or None,
        "size_id": size_id,
        "status_id": status_id,
        "package_size_id": package_size_id,
        "isbn": (isbn or "").strip() or None,
        "is_unisex": is_unisex,
        "disposal_conditions": disposal_conditions,
        "video_game_rating_id": video_game_rating_id,
        "sku": (sku or "").strip() or None,
        "location": (location or "").strip() or None,
    }
    for key, value in optional.items():
        if value is not None and value != "":
            payload[key] = value
    # ``brand_id`` beats the free-text ``brand`` on Dotb's side: never send both.
    if payload.get("brand_id") is not None:
        payload.pop("brand", None)
    colors = clamp_color_ids(color_ids)
    if colors:
        payload["color_ids"] = colors
    attributes = normalise_attributes(item_attributes)
    if attributes:
        payload["item_attributes"] = attributes
    if isinstance(model, Mapping) and model:
        payload["model"] = dict(model)
    checked_parcel = validate_parcel(parcel)
    if checked_parcel is not None:
        payload["parcel"] = checked_parcel
    if purchase_price_cents is not None:
        payload["purchase_price"] = price_to_decimal(purchase_price_cents)
    return payload


# --------------------------------------------------------------------------- #
# the publish-schedule bodies (Stage 2B)
# --------------------------------------------------------------------------- #
def schedule_moment(value: datetime | str) -> str:
    """One ``scheduled_at`` as the ISO 8601 string Dotb wants — **with an offset**.

    Dotb's documented rule is ISO 8601 with an offset, so a naive moment is refused here rather
    than by Dotb. A string is accepted too (the route hands over whatever the caller typed) as
    long as it parses and carries an offset.
    """
    moment = value
    if isinstance(moment, str):
        text = moment.strip()
        if not text:
            raise VintedItemInvalidError(
                "Pick the moment this should be published.", field="scheduled_at"
            )
        try:
            moment = datetime.fromisoformat(text)
        except ValueError as exc:
            raise VintedItemInvalidError(
                f"{text!r} is not an ISO 8601 moment (use 2026-12-28T09:30:00+00:00).",
                field="scheduled_at",
            ) from exc
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise VintedItemInvalidError(
            "scheduled_at needs a timezone offset — a local moment is ambiguous.",
            field="scheduled_at",
        )
    return moment.isoformat()


def build_schedule_payload(
    *, item_id: str | None, scheduled_at: datetime | str, publish: bool = True
) -> dict[str, Any]:
    """The ``POST /items/{id}/schedule`` body: one item, one moment, one publish flag.

    ``publish: false`` is the Vinted-draft case (a draft exists on Vinted, nothing goes live) —
    still a call that acts on Vinted, so it sits behind the same gate.
    """
    item = (item_id or "").strip()
    if not item:
        raise VintedItemInvalidError(
            "Prepare the Dotb draft before scheduling it — there is no item id yet.",
            field="dotb_item_id",
        )
    return {
        "item_id": item,
        "scheduled_at": schedule_moment(scheduled_at),
        "publish": bool(publish),
    }


def build_bulk_schedule_payload(
    rows: Iterable[tuple[str | None, datetime | str]], *, publish: bool = True
) -> dict[str, Any]:
    """The ``POST /items/schedule`` body: one entry per item, each with its own paced moment.

    An empty batch or the same item twice is refused before the call (the second one would
    quietly overwrite the first slot on Dotb's side).
    """
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item_id, scheduled_at in rows:
        entry = build_schedule_payload(
            item_id=item_id, scheduled_at=scheduled_at, publish=publish
        )
        if entry["item_id"] in seen:
            raise VintedItemInvalidError(
                f"Dotb item {entry['item_id']} is in the batch twice.", field="items"
            )
        seen.add(entry["item_id"])
        items.append(entry)
    if not items:
        raise VintedItemInvalidError("There is nothing to schedule.", field="items")
    return {"items": items}


__all__ = [
    "ALLOWED_PHOTO_CONTENT_TYPES",
    "COUNTRY_ALIASES",
    "COUNTRY_CURRENCY",
    "DESCRIPTION_MAX_CHARS",
    "DESCRIPTION_MIN_CHARS",
    "MAX_COLOR_IDS",
    "MAX_NON_TITLE_CAPITALS",
    "MAX_PHOTO_BYTES",
    "NO_BRAND_ID",
    "PARCEL_MAX_SIDE_CM",
    "PARCEL_MAX_SIDES_SUM_CM",
    "PARCEL_WEIGHT_UNDER_KG",
    "TITLE_MAX_CHARS",
    "TITLE_MIN_CHARS",
    "build_bulk_schedule_payload",
    "build_item_payload",
    "build_schedule_payload",
    "check_photo_bytes",
    "clamp_color_ids",
    "count_non_title_capitals",
    "currency_for_country",
    "default_package_size_id",
    "normalise_attributes",
    "normalise_country",
    "photo_content_type",
    "photo_fingerprint",
    "price_cents_from_decimal",
    "price_to_decimal",
    "schedule_moment",
    "validate_description",
    "validate_parcel",
    "validate_title",
]