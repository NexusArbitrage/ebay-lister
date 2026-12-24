"""Sell Metadata *item condition policies*: what a leaf category actually accepts.

``bulkCreateOrReplaceInventoryItem`` only accepts the condition grades the **leaf category**
publishes. A category that offers just ``New`` / ``Used`` rejects ``USED_GOOD`` with error
``25002`` ("Invalid condition") *after* the whole bulk batch has been paid for, which is the
kind of failure that only shows up on the first real listing.

eBay publishes that per-category list in the Sell Metadata API, so this module reads it once:

* ``GET /sell/metadata/v1/marketplace/{marketplace_id}/get_item_condition_policies`` with
  ``filter=categoryIds:{category_id}`` returns ``itemConditions[]`` — each entry carries a
  numeric ``conditionId`` and eBay's own ``conditionDescription`` (``"Used"`` for ``3000``);
* :data:`CONDITION_ENUM_BY_ID` turns those ids into the Inventory API ``ConditionEnum`` the
  mapper sends (``3000`` → ``USED_EXCELLENT``);
* the answer is cached per ``(marketplace_id, category_id)`` in **two** layers, so the mapper and
  the approval gate can ask "may this category use that grade?" with **no network call** —
  publishing stays local, exactly like the policy and taxonomy caches (PLAN.md §4.7 / D10): in
  process (a fast path) and in ``ebay_category_conditions`` (the record, migration ``0021``).

The table is what lets the publish worker — a different process, or the same one after a
restart — answer that question at all. Before ``0021`` the cache was process-local only, so a
run whose process had never opened the conditions dropdown sent every grade as written: run 9
lost six of eight items to ``25021`` that way. :func:`store_conditions` is the write-through
every fetch now takes, and :func:`load_conditions` is the DB-first read the mapper and the
approval gate use. A fetch that answers nothing writes **no** rows, so "never fetched" and "eBay
published nothing" stay different states — only the former is worth another request.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ValidationAppError
from app.db.base import utcnow
from app.models.ebay import EbayCategoryCondition
from app.services.ebay.client import EbayClient

#: Sell Metadata endpoint; ``marketplace_id`` is part of the path, not a query parameter.
CONDITION_POLICIES_PATH = (
    "/sell/metadata/v1/marketplace/{marketplace_id}/get_item_condition_policies"
)

#: eBay's Inventory API ``ConditionEnum`` per Sell Metadata ``conditionId``. The ids are the
#: Trading API ``ConditionID`` values, so they are the same in every marketplace.
CONDITION_ENUM_BY_ID: dict[int, str] = {
    1000: "NEW",
    1500: "NEW_OTHER",
    3000: "USED_EXCELLENT",
    4000: "USED_VERY_GOOD",
    5000: "USED_GOOD",
    6000: "USED_ACCEPTABLE",
    7000: "FOR_PARTS_OR_NOT_WORKING",
}

#: The inverse map (``"USED_GOOD"`` → ``5000``), handy for diagnostics and the payload tests.
CONDITION_ID_BY_ENUM: dict[str, int] = {
    enum: condition_id for condition_id, enum in CONDITION_ENUM_BY_ID.items()
}

#: eBay's "Used" bucket: the one grade a category falls back to when it publishes no granular
#: used grades at all (its ``conditionDescription`` is literally ``"Used"``).
USED_EXCELLENT_ENUM = "USED_EXCELLENT"
USED_EXCELLENT_ID = 3000

#: Grades that may be *collapsed* to :data:`USED_EXCELLENT_ENUM` when the category forbids
#: them — an honest downgrade of the description, never an upgrade.
COLLAPSIBLE_USED_ENUMS: tuple[str, ...] = ("USED_VERY_GOOD", "USED_GOOD", "USED_ACCEPTABLE")

#: Fallback display text when eBay omits ``conditionDescription`` (it never should).
DEFAULT_LABELS: dict[str, str] = {
    "NEW": "New",
    "NEW_OTHER": "New other (see details)",
    "USED_EXCELLENT": "Used",
    "USED_VERY_GOOD": "Used - very good",
    "USED_GOOD": "Used - good",
    "USED_ACCEPTABLE": "Used - acceptable",
    "FOR_PARTS_OR_NOT_WORKING": "For parts or not working",
}

#: Same code the mapper raises for a non-numeric category id (kept local: the mapper imports
#: this module, so importing the mapper back would be a cycle).
INVALID_CATEGORY_CODE = "CATEGORY_INVALID"


@dataclass(frozen=True, slots=True)
class ConditionOption:
    """One grade a category allows: the Sell Metadata id, the ``ConditionEnum`` and the label."""

    condition_id: int
    condition_code: str
    label: str

    def as_dict(self) -> dict[str, Any]:
        """The JSON shape both the API route and the publish error details use."""
        return {
            "condition_id": self.condition_id,
            "condition_code": self.condition_code,
            "label": self.label,
        }


# --------------------------------------------------------------------------- #
# Process-local cache (keyed per marketplace *and* category)
# --------------------------------------------------------------------------- #
_condition_cache: dict[tuple[str, str], tuple[ConditionOption, ...]] = {}
_cache_lock = threading.Lock()


def _cache_key(marketplace_id: str, category_id: str) -> tuple[str, str]:
    """Normalise the cache key: the marketplace upper-cased, the category id trimmed."""
    return (str(marketplace_id or "").strip().upper(), str(category_id or "").strip())


def cached_conditions(marketplace_id: str, category_id: str) -> list[ConditionOption] | None:
    """The cached list for one category, or ``None`` when nothing is known yet.

    ``None`` and ``[]`` mean different things: ``None`` is "never fetched", ``[]`` is "fetched,
    but eBay published nothing" — and only the former is worth another request.
    """
    with _cache_lock:
        known = _condition_cache.get(_cache_key(marketplace_id, category_id))
    return list(known) if known is not None else None


def remember_conditions(
    marketplace_id: str, category_id: str, options: list[ConditionOption]
) -> None:
    """Cache one category's list (an empty list is *not* cached — it would block a retry)."""
    if not options:
        return
    with _cache_lock:
        _condition_cache[_cache_key(marketplace_id, category_id)] = tuple(options)


def reset_condition_cache() -> None:
    """Drop every cached list (tests use this; so does a marketplace switch)."""
    with _cache_lock:
        _condition_cache.clear()


# --------------------------------------------------------------------------- #
# Durable cache (``ebay_category_conditions``, migration 0021)
# --------------------------------------------------------------------------- #
def load_conditions(
    db: Session, marketplace_id: str, category_id: str
) -> list[ConditionOption] | None:
    """The persisted grades for one category, or ``None`` when the table has none for it.

    This is the read the mapper and the approval gate use, and it costs **0 eBay calls**: after
    a restart the durable cache is the only thing that knows what the category publishes, so it
    is consulted first and warms the in-process fast path on a hit. ``None`` keeps meaning
    "never fetched" — a category with no rows is left unchecked rather than treated as
    publishing nothing.
    """
    marketplace, category = _cache_key(marketplace_id, category_id)
    if not marketplace or not category:
        return None
    rows = list(
        db.scalars(
            select(EbayCategoryCondition)
            .where(
                EbayCategoryCondition.marketplace_id == marketplace,
                EbayCategoryCondition.category_id == category,
            )
            .order_by(EbayCategoryCondition.condition_id)
        )
    )
    if not rows:
        return None
    options = [
        ConditionOption(
            condition_id=int(row.condition_id),
            condition_code=row.condition_code,
            label=row.label,
        )
        for row in rows
    ]
    remember_conditions(marketplace, category, options)
    return options


def store_conditions(
    db: Session,
    marketplace_id: str,
    category_id: str,
    options: list[ConditionOption],
    *,
    fetched_at: datetime | None = None,
) -> int:
    """Write-through one category's grades (0 claims for an empty answer).

    The whole set for ``(marketplace_id, category_id)`` is replaced, so a grade eBay stopped
    publishing cannot linger in the table. Rows are only flushed — the caller commits, exactly
    like :func:`app.services.ebay.taxonomy.sync_category_aspects`. Returns the row count.
    """
    marketplace, category = _cache_key(marketplace_id, category_id)
    if not marketplace or not category or not options:
        return 0
    stamp = fetched_at or utcnow()
    db.execute(
        delete(EbayCategoryCondition).where(
            EbayCategoryCondition.marketplace_id == marketplace,
            EbayCategoryCondition.category_id == category,
        )
    )
    for option in options:
        db.add(
            EbayCategoryCondition(
                marketplace_id=marketplace,
                category_id=category,
                condition_id=int(option.condition_id),
                condition_code=option.condition_code,
                label=option.label,
                fetched_at=stamp,
            )
        )
    db.flush()
    return len(options)


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def parse_item_conditions(payload: Mapping[str, Any]) -> list[ConditionOption]:
    """``get_item_condition_policies`` → the grades this category allows, ids ascending.

    eBay answers ``{"itemConditionPolicies": [{"categoryId": …, "itemConditions": [...]}]}``;
    some responses flatten that to a bare ``{"itemConditions": [...]}``, so both shapes are
    read. Entries whose ``conditionId`` has no Inventory API ``ConditionEnum`` (a grade eBay
    added after this app was written) are dropped: the publisher could not send them anyway.
    """
    entries: list[Any] = []
    policies: Any = payload.get("itemConditionPolicies")
    if isinstance(policies, Mapping):
        policies = [policies]
    if isinstance(policies, list):
        for policy in policies:
            if not isinstance(policy, Mapping):
                continue
            nested = policy.get("itemConditions")
            if isinstance(nested, list):
                entries.extend(nested)

    flattened = payload.get("itemConditions")
    if isinstance(flattened, Mapping):
        entries.append(flattened)
    elif isinstance(flattened, list):
        entries.extend(flattened)

    options: list[ConditionOption] = []
    seen: set[int] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        try:
            condition_id = int(entry.get("conditionId"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        condition_code = CONDITION_ENUM_BY_ID.get(condition_id, "")
        if not condition_code or condition_id in seen:
            continue
        label = str(entry.get("conditionDescription") or "").strip() or DEFAULT_LABELS.get(
            condition_code, condition_code
        )
        options.append(
            ConditionOption(condition_id=condition_id, condition_code=condition_code, label=label)
        )
        seen.add(condition_id)

    # A stable order is what makes the dropdown readable: New → Used → For parts.
    return sorted(options, key=lambda option: option.condition_id)


# --------------------------------------------------------------------------- #
# Lookup
# --------------------------------------------------------------------------- #
def fetch_item_conditions(
    client: EbayClient, category_id: str, *, settings: Settings | None = None
) -> list[ConditionOption]:
    """The real Sell Metadata call (one metered request); nothing is cached here."""
    resolved = settings or get_settings()
    payload = client.get_json(
        CONDITION_POLICIES_PATH.format(marketplace_id=resolved.ebay_marketplace_id),
        params={"filter": f"categoryIds:{str(category_id).strip()}"},
    )
    return parse_item_conditions(payload)


def get_item_conditions(
    client: EbayClient,
    category_id: str,
    *,
    settings: Settings | None = None,
    refresh: bool = False,
    db: Session | None = None,
) -> list[ConditionOption]:
    """Allowed conditions for one leaf category: cache first, at most one eBay call.

    Never raises for a cold cache — it fills it. A non-numeric category id is a local ``422``
    instead of an eBay round-trip, and unconfigured credentials simply answer ``[]`` (the
    review UI then keeps its preset list).

    ``db`` makes the lookup durable: a miss reads ``ebay_category_conditions`` before spending
    the call, and a fetched answer is written through (:func:`store_conditions`, flushed but not
    committed — the caller owns the transaction). Without a session the answer is only cached in
    process, which is what the pure unit tests exercise.
    """
    resolved = settings or get_settings()
    code = str(category_id or "").strip()
    if not code:
        raise ValidationAppError(
            "Send the eBay category id whose conditions you want.",
            code=INVALID_CATEGORY_CODE,
            details={"fields": {"category_id": "Pick a leaf eBay category."}},
        )
    if not code.isdigit():
        raise ValidationAppError(
            f"'{code}' is not an eBay category id (eBay ids are numeric).",
            code=INVALID_CATEGORY_CODE,
            details={"fields": {"category_id": "Pick a leaf eBay category from the picker."}},
        )

    marketplace = resolved.ebay_marketplace_id
    if not refresh:
        known = cached_conditions(marketplace, code)
        if known is not None:
            return known
        if db is not None:
            persisted = load_conditions(db, marketplace, code)
            if persisted is not None:
                return persisted
    if not resolved.ebay_configured:
        return []

    options = fetch_item_conditions(client, code, settings=resolved)
    remember_conditions(marketplace, code, options)
    if db is not None:
        store_conditions(db, marketplace, code, options)
    return options


def describe_conditions(options: list[ConditionOption]) -> str:
    """``"New (1000), Used (3000)"`` — the permitted set, spelled the way eBay labels it."""
    return ", ".join(f"{option.label} ({option.condition_id})" for option in options)


__all__ = [
    "COLLAPSIBLE_USED_ENUMS",
    "CONDITION_ENUM_BY_ID",
    "CONDITION_ID_BY_ENUM",
    "CONDITION_POLICIES_PATH",
    "DEFAULT_LABELS",
    "INVALID_CATEGORY_CODE",
    "USED_EXCELLENT_ENUM",
    "USED_EXCELLENT_ID",
    "ConditionOption",
    "cached_conditions",
    "describe_conditions",
    "fetch_item_conditions",
    "get_item_conditions",
    "load_conditions",
    "parse_item_conditions",
    "remember_conditions",
    "reset_condition_cache",
    "store_conditions",
]
