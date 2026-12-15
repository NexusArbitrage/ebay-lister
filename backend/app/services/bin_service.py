"""Storage-bin assignment: normalise, list and bulk put-away.

`products.storage_bin` is local data — a shelf label eBay never sees — so every write here is
a pure database update: **0 eBay calls**, no status change, no audit row. The three operations
share one canonical form (:func:`normalise_bin_value`: trim, upper-case, blank → ``None``) so
the bin filter, the autocomplete list and the pick-list walk order can never disagree about
whether ``" bin-a3 "`` and ``"BIN-A3"`` are the same shelf (they are).

:func:`bin_sort_key` is a *natural* sort ("A-2" before "A-10", not lexicographic "A-10" before
"A-2"). Each token is tagged — ``(0, int)`` for a digit run and ``(1, text)`` for a text run —
so a mixed shelf scheme (numeric-leading ``"3"`` beside alpha-leading ``"A-2"``) still compares
without a Python ``TypeError``. Unassigned items get their own leading tag and sort **last**,
which is what keeps the "not put away yet" rows at the bottom of a shelf walk.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.db.base import utcnow
from app.models.product import Product

#: Digit runs inside a label: ``"A-2"`` → ``["A-", "2", ""]``.
_TOKEN_SPLIT: Final = re.compile(r"(\d+)")

#: One tagged token: ``(0, int)`` for digits, ``(1, casefolded text)`` for text.
TaggedToken = tuple[int, int | str]

#: Sort key: ``(assigned?, tokens)`` — assigned bins first, unassigned (``(1, ())``) last.
BinSortKey = tuple[int, tuple[TaggedToken, ...]]

#: ``0`` sorts before ``1``, so unassigned rows land at the end of any bin ordering.
_ASSIGNED_FLAG: Final = 0
_UNASSIGNED_FLAG: Final = 1


def normalise_bin_value(value: str | None) -> str | None:
    """``" bin-a3 "`` → ``"BIN-A3"``; blank/whitespace → ``None``.

    Mirrors the schema-level :class:`app.schemas.common.BinStr` normaliser (which also enforces
    the 64-character cap); this one is for values already in the database.
    """
    if value is None:
        return None
    cleaned = value.strip().upper()
    return cleaned or None


def bin_sort_key(value: str | None) -> BinSortKey:
    """Natural, case-insensitive shelf order with unassigned labels last.

    ``"A-2"`` sorts before ``"A-10"`` (numeric runs compare as numbers) and ``"3"`` sorts
    before ``"A-2"`` (the tag compares before the payload, so int never compares to str).
    Unassigned and whitespace-only values share the single last bucket, in original order
    (Python's sort is stable).
    """
    cleaned = normalise_bin_value(value)
    if cleaned is None:
        return (_UNASSIGNED_FLAG, ())
    tokens: list[TaggedToken] = []
    for part in _TOKEN_SPLIT.split(cleaned):
        if not part:
            continue
        if part.isdigit():
            tokens.append((0, int(part)))
        else:
            tokens.append((1, part.casefold()))
    return (_ASSIGNED_FLAG, tuple(tokens))


def list_bins(db: Session) -> list[str]:
    """Every distinct bin label, canonicalised and in natural shelf order.

    Normalised in SQL (``UPPER(TRIM(storage_bin))``) so legacy rows written before the
    normaliser existed still fold into one entry; whitespace-only labels are dropped as
    unassigned. A single local read — no eBay call.
    """
    rows = db.scalars(
        select(func.upper(func.trim(Product.storage_bin)))
        .where(Product.storage_bin.is_not(None))
        .distinct()
    )
    bins = {cleaned for cleaned in (normalise_bin_value(row) for row in rows) if cleaned}
    return sorted(bins, key=bin_sort_key)


@dataclass(frozen=True, slots=True)
class BinAssignOutcome:
    """What one bulk put-away changed: the target bin and the ids on either side."""

    storage_bin: str | None
    updated_ids: tuple[int, ...] = ()
    unchanged_ids: tuple[int, ...] = ()


def assign_bin(
    db: Session, product_ids: Sequence[int], storage_bin: str | None
) -> BinAssignOutcome:
    """Bulk put-away/relocation: set (or clear) the bin on every listed product.

    All-or-nothing: every id is resolved *before* any row is touched, so one bad id raises
    ``404`` with ``details.missing_ids`` and nothing changes. Editable in every status
    (including ``SOLD``/``ENDED``/``ARCHIVED``) because a shelf position is physical stock,
    not listing data — no status transition, no history row, no eBay call. Products already
    holding the canonical bin are reported as ``unchanged_ids`` and keep their ``updated_at``;
    the rest share one timestamp.
    """
    target = normalise_bin_value(storage_bin)
    wanted = tuple(dict.fromkeys(int(product_id) for product_id in product_ids))
    if not wanted:
        return BinAssignOutcome(storage_bin=target)

    products = list(db.scalars(select(Product).where(Product.id.in_(wanted))))
    by_id = {product.id: product for product in products}
    missing = sorted(product_id for product_id in wanted if product_id not in by_id)
    if missing:
        raise NotFoundError(
            f"No product(s) with id {', '.join(str(value) for value in missing)}.",
            details={"missing_ids": missing},
        )

    now = utcnow()
    updated: list[int] = []
    unchanged: list[int] = []
    for product_id in wanted:
        product = by_id[product_id]
        if product.storage_bin == target:
            unchanged.append(product_id)
            continue
        product.storage_bin = target
        product.updated_at = now
        updated.append(product_id)
    if updated:
        db.flush()
    return BinAssignOutcome(
        storage_bin=target,
        updated_ids=tuple(updated),
        unchanged_ids=tuple(unchanged),
    )


__all__ = [
    "BinAssignOutcome",
    "BinSortKey",
    "TaggedToken",
    "assign_bin",
    "bin_sort_key",
    "list_bins",
    "normalise_bin_value",
]
