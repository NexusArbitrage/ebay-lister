"""Category-tree and item-aspect cache (PLAN.md §4.7 / D11 / §10.4).

The publishing path must be able to answer "is this category real?" and "what aspects does it
need?" without an eBay call, so:

* ``sync_categories`` pulls the **whole tree in one call** and flattens it into
  ``ebay_categories`` (with ``full_path`` for the picker);
* ``sync_category_aspects`` fetches aspects **on demand** for ≤ 10 categories and caches them
  in ``ebay_category_aspects``;
* the read helpers (:func:`search_categories`, :func:`get_cached_aspects`) never leave the
  database, which is what keeps ``GET /api/v1/ebay/categories?q=`` at 0 external calls.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ValidationAppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import AspectCardinality, AspectMode
from app.models.ebay import EbayCategory, EbayCategoryAspect, EbayCategorySuggestion
from app.services.ebay.auth import OAUTH_SCOPES
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayApiError

logger = get_logger("ebay.taxonomy")

#: The Commerce scope every Taxonomy call needs (see :mod:`app.services.ebay.auth`).
COMMERCE_SCOPE = OAUTH_SCOPES[0]

DEFAULT_TREE_PATH = "/commerce/taxonomy/v1/get_default_category_tree_id"
CATEGORY_TREE_PATH = "/commerce/taxonomy/v1/category_tree/{tree_id}"
ITEM_ASPECTS_PATH = "/commerce/taxonomy/v1/category_tree/{tree_id}/get_item_aspects_for_category"
CATEGORY_SUGGESTIONS_PATH = (
    "/commerce/taxonomy/v1/category_tree/{tree_id}/get_category_suggestions"
)

#: eBay accepts at most 10 category ids per aspect request (PLAN.md §10.4).
MAX_ASPECT_CATEGORIES = 10

#: Default page size for the category picker, and its hard ceiling.
DEFAULT_SEARCH_LIMIT = 25
MAX_SEARCH_LIMIT = 100

#: How many runner-up suggestions are kept on ``products.category_candidates`` (3–5 chips).
MAX_CATEGORY_CANDIDATES = 5

#: Longest fallback query (significant title words) when the full title returns nothing.
MAX_FALLBACK_WORDS = 6

#: Warning when eBay answered but the local tree is empty: the user must sync in Settings.
MSG_CATEGORY_TREE_NOT_SYNCED = (
    "eBay returned category suggestions but the local category tree has no rows for tree "
    "{tree_id} — run “Sync Categories” on the Settings page so leaf categories can be verified."
)

#: Spellings of the same fact, lower-cased. eBay's own name for one aspect varies by leaf category
#: (``MPN`` in some, ``Manufacturer Part Number`` in others) and a draft written before the
#: category was known may use either, so one spelling answers the others at the approval gate, in
#: the aspect-fill merge and in the published payload. ``mapper.BRAND_ASPECT_NAMES`` /
#: ``mapper.MPN_ASPECT_NAMES`` are these tuples — one vocabulary, not two.
ASPECT_ALIASES: dict[str, tuple[str, ...]] = {
    "brand": ("brand",),
    "mpn": ("mpn", "manufacturer part number"),
}

#: Aspect names kept on a category change even when the leaf does not list them (mirrors the
#: mapper's Brand/MPN pairing, so the dedicated columns are never dropped).
PRESERVED_ASPECT_NAMES = frozenset(name for group in ASPECT_ALIASES.values() for name in group)

#: eBay's ceiling for one aspect value; a longer one fails the whole bulk batch with ``25002``
#: (run 9 sent an 81-character comma-joined ``Features`` string as a single value).
MAX_ASPECT_VALUE_CHARS = 65

#: Values a draft uses for "we do not know", lower-cased. ``Does not apply`` is the one eBay
#: itself documents — for ``Brand`` / ``MPN`` only. On any other aspect it is a *value* eBay
#: rejects when the aspect is typed (``FCC ID`` is 4–19 alphanumerics, ``Durability Guarantee``
#: is a number 3–99, ``Device Charging Range`` is ``min-max``), which is how run 9 lost item 25.
PLACEHOLDER_ASPECT_VALUES = frozenset(
    {"does not apply", "does not apply.", "n/a", "na", "none", "not applicable"}
)


def is_placeholder_aspect_value(value: object) -> bool:
    """``True`` when ``value`` is one of the "unknown" placeholders listed above."""
    return str(value or "").strip().lower() in PLACEHOLDER_ASPECT_VALUES


def aspect_alias_names(name: str) -> tuple[str, ...]:
    """Every spelling of ``name`` (lower-cased): its alias group, or ``(name,)`` when ungrouped."""
    wanted = str(name or "").strip().lower()
    if not wanted:
        return ()
    for group in ASPECT_ALIASES.values():
        if wanted in group:
            return group
    return (wanted,)

_WORD_RE = re.compile(r"[0-9A-Za-z\u00C0-\u024F]+(?:-[0-9A-Za-z\u00C0-\u024F]+)*")


@dataclass(slots=True)
class CategorySyncResult:
    """What one ``POST /ebay/sync/categories`` did."""

    tree_id: str
    marketplace_id: str
    fetched_at: datetime
    categories: int = 0
    tree_version: str | None = None


@dataclass(slots=True)
class AspectSyncResult:
    """What one ``POST /ebay/sync/aspects`` did."""

    tree_id: str
    fetched_at: datetime
    categories: list[str] = field(default_factory=list)
    aspects: int = 0
    per_category: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CategoryCandidate:
    """One suggested eBay leaf category in the shape stored on ``products.category_candidates``.

    ``selectable`` is ``True`` for a leaf the local ``ebay_categories`` row says can hold an
    offer, and ``False`` for a parent category (the review UI renders those as disabled chips).
    ``source`` records which query produced it: ``"ebay_suggestions"`` for the full title or
    ``"ebay_suggestions_fallback"`` for the shortened retry query.
    """

    category_id: str
    category_name: str
    category_path: str
    relevancy: float | None = None
    selectable: bool = True
    source: str = "ebay_suggestions"

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe shape persisted to ``products.category_candidates``."""
        return {
            "category_id": self.category_id,
            "category_name": self.category_name,
            "category_path": self.category_path,
            "relevancy": self.relevancy,
            "selectable": self.selectable,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CategoryCandidate | None:
        """Rebuild a candidate from stored JSON (``None`` for a nameless entry)."""
        category_id = str(raw.get("category_id") or "").strip()
        if not category_id:
            return None
        name = str(raw.get("category_name") or "").strip()
        return cls(
            category_id=category_id,
            category_name=name,
            category_path=str(raw.get("category_path") or name).strip(),
            relevancy=_float_or_none(raw.get("relevancy")),
            selectable=bool(raw.get("selectable", True)),
            source=str(raw.get("source") or "ebay_suggestions"),
        )


@dataclass(frozen=True, slots=True)
class AspectConstraint:
    """One cached aspect in the shape the validators, the mapper and the prompt share.

    Deliberately a value object rather than an ORM row: the approval gate, the inventory editor,
    the payload builder and the AI prompt all read the same frozen object, so none of them can
    accidentally write through to the session — and ``allowed_values`` is a tuple, which makes
    "is this value on eBay's list?" a pure, testable question.

    ``data_type`` is eBay's ``aspectDataType`` (``STRING`` / ``NUMBER`` / ``DATE`` …). It is what
    tells a free-text aspect whose value must still parse (``Durability Guarantee`` is a
    ``NUMBER``): ``Does not apply`` is a legal free-text answer to a *string* aspect and a
    guaranteed rejection here.
    """

    name: str
    is_required: bool = False
    selection_only: bool = False
    cardinality: AspectCardinality | None = None
    allowed_values: tuple[str, ...] = ()
    data_type: str | None = None

    @property
    def is_numeric(self) -> bool:
        """``True`` when eBay's ``aspectDataType`` says the value must be a number."""
        return str(self.data_type or "").strip().upper() == "NUMBER"

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe shape — what the prompt hint and the cache digest are built from."""
        return {
            "name": self.name,
            "required": self.is_required,
            "selection_only": self.selection_only,
            "values": list(self.allowed_values),
        }


def _taxonomy_json(
    client: EbayClient,
    path: str,
    *,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One Taxonomy **GET** with query parameters; a 403 becomes the instruction the owner can
    actually act on.

    Every Commerce Taxonomy endpoint this app calls (``get_default_category_tree_id``,
    ``category_tree/{id}``, ``get_item_aspects_for_category``, ``getCategorySuggestions``) is a
    read served only over ``GET`` with query parameters — eBay answers a ``POST`` (or a JSON
    body) with ``400 2004: Invalid request``. There is deliberately no ``POST`` branch here.

    Taxonomy is the only part of the app that needs eBay's bare ``api_scope`` grant, so a refresh
    token minted before that scope was added fails here while the publisher keeps working — which
    is exactly the moment a vague "HTTP 403" costs an hour.
    """
    try:
        return client.get_json(path, params=params)
    except EbayApiError as exc:
        if exc.http_status != 403:
            raise
        raise EbayApiError(
            f"{exc} The refresh token has no {COMMERCE_SCOPE} grant: re-run "
            "scripts/ebay_oauth_bootstrap.py and replace EBAY_REFRESH_TOKEN.",
            endpoint=exc.endpoint,
            http_status=exc.http_status,
            errors=exc.errors,
        ) from exc


def resolve_tree_id(db: Session, client: EbayClient, *, settings: Settings | None = None) -> str:
    """The category tree id for this marketplace: explicit setting first, else 1 lookup."""
    resolved = settings or get_settings()
    configured = (resolved.ebay_category_tree_id or "").strip()
    if configured and configured != "0":
        return configured

    payload = _taxonomy_json(
        client, DEFAULT_TREE_PATH, params={"marketplace_id": resolved.ebay_marketplace_id}
    )
    tree_id = str(payload.get("categoryTreeId") or configured or "0").strip()
    logger.info("Default category tree for %s is %s", resolved.ebay_marketplace_id, tree_id)
    return tree_id


def sync_categories(
    db: Session,
    client: EbayClient,
    *,
    tree_id: str | None = None,
    settings: Settings | None = None,
) -> CategorySyncResult:
    """Download and flatten the whole category tree (1–2 eBay calls)."""
    resolved = settings or get_settings()
    marketplace = resolved.ebay_marketplace_id
    effective_tree = (tree_id or "").strip() or (
        (resolved.ebay_category_tree_id or "").strip() or None
    )
    if effective_tree is None or effective_tree == "0":
        effective_tree = resolve_tree_id(db, client, settings=resolved)

    payload = _taxonomy_json(
        client,
        CATEGORY_TREE_PATH.format(tree_id=effective_tree),
        params={"marketplace_id": marketplace},
    )
    root = payload.get("rootCategoryNode")
    rows = list(_flatten_tree(root)) if isinstance(root, dict) else []

    fetched_at = utcnow()
    for row in rows:
        _upsert_category(
            db, tree_id=effective_tree, marketplace=marketplace, row=row, fetched_at=fetched_at
        )
    db.flush()

    logger.info("Cached %s categories from tree %s (%s)", len(rows), effective_tree, marketplace)
    return CategorySyncResult(
        tree_id=effective_tree,
        marketplace_id=marketplace,
        fetched_at=fetched_at,
        categories=len(rows),
        tree_version=(
            str(payload.get("categoryTreeVersion")) if payload.get("categoryTreeVersion") else None
        ),
    )


def _flatten_tree(root: dict[str, Any]) -> list[dict[str, Any]]:
    """Depth-first walk of ``rootCategoryNode`` into flat rows with a readable path."""
    rows: list[dict[str, Any]] = []
    stack: list[tuple[dict[str, Any], str | None, tuple[str, ...]]] = []
    raw_root_category = root.get("category")
    root_category: dict[str, Any] = raw_root_category if isinstance(raw_root_category, dict) else {}
    root_id = str(root_category.get("categoryId") or "")
    # The synthetic root ("Root"/"eBay") is not a sellable category, so its *children* start
    # the path — that keeps ``full_path`` readable ("Women's Clothing > Dresses").
    for child in root.get("childCategoryTreeNodes") or []:
        if isinstance(child, dict):
            stack.append((child, root_id or None, ()))

    while stack:
        node, parent_id, prefix = stack.pop()
        raw_category = node.get("category")
        category: dict[str, Any] = raw_category if isinstance(raw_category, dict) else {}
        category_id = str(category.get("categoryId") or "").strip()
        name = str(category.get("categoryName") or "").strip()
        if category_id and name:
            path = (*prefix, name)
            children = node.get("childCategoryTreeNodes") or []
            rows.append(
                {
                    "category_id": category_id,
                    "name": name,
                    "parent_category_id": parent_id,
                    "full_path": " > ".join(path),
                    "is_leaf": not children,
                }
            )
            for child in children:
                if isinstance(child, dict):
                    stack.append((child, category_id, path))
    return rows


def _upsert_category(
    db: Session,
    *,
    tree_id: str,
    marketplace: str,
    row: dict[str, Any],
    fetched_at: datetime,
) -> EbayCategory:
    """Insert or refresh one flattened category row."""
    category_id = str(row["category_id"])
    existing = db.scalar(
        select(EbayCategory).where(
            EbayCategory.category_tree_id == tree_id,
            EbayCategory.category_id == category_id,
        )
    )
    if existing is None:
        existing = EbayCategory(category_tree_id=tree_id, category_id=category_id, name="")
        db.add(existing)
    existing.name = str(row["name"])
    existing.parent_category_id = row.get("parent_category_id")
    existing.full_path = row.get("full_path")
    existing.is_leaf = bool(row.get("is_leaf", True))
    existing.marketplace_id = marketplace
    existing.fetched_at = fetched_at
    return existing


def sync_category_aspects(
    db: Session,
    client: EbayClient,
    category_ids: list[str],
    *,
    tree_id: str | None = None,
    settings: Settings | None = None,
) -> AspectSyncResult:
    """Fetch and cache item aspects for up to 10 categories (one call each)."""
    requested = list(dict.fromkeys(str(cid).strip() for cid in category_ids if str(cid).strip()))
    if not requested:
        raise ValidationAppError("Send at least one category id.", code="NO_CATEGORIES_SELECTED")
    if len(requested) > MAX_ASPECT_CATEGORIES:
        raise ValidationAppError(
            f"At most {MAX_ASPECT_CATEGORIES} categories can be synced per request.",
            code="TOO_MANY_CATEGORIES",
            details={"limit": MAX_ASPECT_CATEGORIES, "requested": len(requested)},
        )

    resolved = settings or get_settings()
    effective_tree = (tree_id or "").strip() or (
        (resolved.ebay_category_tree_id or "").strip() or None
    )
    if effective_tree is None or effective_tree == "0":
        effective_tree = resolve_tree_id(db, client, settings=resolved)

    fetched_at = utcnow()
    result = AspectSyncResult(tree_id=effective_tree, fetched_at=fetched_at)
    for category_id in requested:
        payload = _taxonomy_json(
            client,
            ITEM_ASPECTS_PATH.format(tree_id=effective_tree),
            params={"category_id": category_id},
        )
        aspects = payload.get("aspects")
        entries = (
            [entry for entry in aspects if isinstance(entry, dict)]
            if isinstance(aspects, list)
            else []
        )
        for entry in entries:
            _upsert_aspect(
                db,
                tree_id=effective_tree,
                category_id=category_id,
                entry=entry,
                fetched_at=fetched_at,
            )
        result.categories.append(category_id)
        result.per_category[category_id] = len(entries)
        result.aspects += len(entries)

    db.flush()
    logger.info("Cached %s aspects for %s categories", result.aspects, len(result.categories))
    return result


def _upsert_aspect(
    db: Session,
    *,
    tree_id: str,
    category_id: str,
    entry: dict[str, Any],
    fetched_at: datetime,
) -> EbayCategoryAspect | None:
    """Insert or refresh one cached aspect (``None`` for a nameless entry)."""
    name = str(entry.get("localizedAspectName") or "").strip()
    if not name:
        return None
    raw_constraint = entry.get("aspectConstraint")
    constraint: dict[str, Any] = raw_constraint if isinstance(raw_constraint, dict) else {}
    values = [
        str(value.get("localizedValue"))
        for value in entry.get("aspectValues") or []
        if isinstance(value, dict) and value.get("localizedValue")
    ]

    existing = db.scalar(
        select(EbayCategoryAspect).where(
            EbayCategoryAspect.category_id == category_id,
            EbayCategoryAspect.aspect_name == name,
        )
    )
    if existing is None:
        existing = EbayCategoryAspect(
            category_tree_id=tree_id, category_id=category_id, aspect_name=name
        )
        db.add(existing)
    existing.is_required = bool(constraint.get("aspectRequired", False))
    existing.aspect_mode = _aspect_mode(constraint.get("aspectMode"))
    existing.cardinality = _cardinality(constraint.get("itemToAspectCardinality"))
    existing.data_type = (
        str(constraint.get("aspectDataType")) if constraint.get("aspectDataType") else None
    )
    existing.allowed_values = values or None
    existing.fetched_at = fetched_at
    return existing


def _aspect_mode(value: Any) -> AspectMode | None:
    """``FREE_TEXT`` / ``SELECTION_ONLY`` → enum (anything else is stored as-is when valid)."""
    token = str(value or "").strip().upper()
    try:
        return AspectMode(token)
    except ValueError:
        return None


def _cardinality(value: Any) -> AspectCardinality | None:
    token = str(value or "").strip().upper()
    try:
        return AspectCardinality(token)
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Local reads (0 eBay calls — this is what the picker and the approval gate use)
# --------------------------------------------------------------------------- #
def search_categories(
    db: Session,
    query: str | None = None,
    *,
    tree_id: str | None = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> tuple[list[EbayCategory], int]:
    """Search the cached tree by name/path (or exact id). Returns ``(rows, total)``."""
    effective_tree = (tree_id or "").strip() or None
    text = (query or "").strip()

    condition_list = []
    if effective_tree:
        condition_list.append(EbayCategory.category_tree_id == effective_tree)
    if text:
        pattern = f"%{text}%"
        condition_list.append(
            or_(
                EbayCategory.name.ilike(pattern),
                EbayCategory.full_path.ilike(pattern),
                EbayCategory.category_id == text,
            )
        )

    total = int(
        db.scalar(select(func.count()).select_from(EbayCategory).where(*condition_list)) or 0
    )
    page_size = max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))
    rows = list(
        db.scalars(
            select(EbayCategory)
            .where(*condition_list)
            # Leaves first: a listing can only use a leaf category.
            .order_by(EbayCategory.is_leaf.desc(), EbayCategory.full_path, EbayCategory.name)
            .limit(page_size)
        )
    )
    return rows, total


def get_cached_aspects(db: Session, category_id: str) -> list[EbayCategoryAspect]:
    """Cached aspects for one category, required ones first."""
    return list(
        db.scalars(
            select(EbayCategoryAspect)
            .where(EbayCategoryAspect.category_id == str(category_id))
            .order_by(
                EbayCategoryAspect.is_required.desc(),
                EbayCategoryAspect.aspect_name,
            )
        )
    )


def get_category(db: Session, category_id: str) -> EbayCategory | None:
    """One cached category by id (used to label a draft's category)."""
    return db.scalar(
        select(EbayCategory).where(EbayCategory.category_id == str(category_id)).limit(1)
    )


def parse_category_suggestions(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """``getCategorySuggestions`` → the small parsed list the cache stores.

    Reads ``categorySuggestions[].category{categoryId,categoryName}``, the ancestor path
    (``categoryTreeNodeAncestors[]``, root/eBay labels dropped) and ``relevancy``. Entries
    without an id or name — and duplicates — are skipped, and the API's own ranking order is
    preserved.
    """
    entries = payload.get("categorySuggestions")
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, Mapping):
            continue
        category = entry.get("category")
        if not isinstance(category, Mapping):
            continue
        category_id = str(category.get("categoryId") or "").strip()
        name = str(category.get("categoryName") or "").strip()
        if not category_id or not name or category_id in seen:
            continue

        ordered_ancestors: list[tuple[int, int, dict[str, str]]] = []
        raw_ancestors = entry.get("categoryTreeNodeAncestors")
        if isinstance(raw_ancestors, list):
            for index, ancestor in enumerate(raw_ancestors):
                if not isinstance(ancestor, Mapping):
                    continue
                ancestor_category = ancestor.get("category")
                if not isinstance(ancestor_category, Mapping):
                    continue
                ancestor_name = str(ancestor_category.get("categoryName") or "").strip()
                if not ancestor_name or ancestor_name.lower() in {"root", "ebay"}:
                    continue
                try:
                    sort_level = int(str(ancestor.get("categoryTreeNodeLevel")))
                except (TypeError, ValueError):
                    sort_level = index
                ordered_ancestors.append(
                    (
                        sort_level,
                        index,
                        {
                            "category_id": str(ancestor_category.get("categoryId") or "").strip(),
                            "category_name": ancestor_name,
                        },
                    )
                )
        ordered_ancestors.sort(key=lambda item: (item[0], item[1]))

        parsed.append(
            {
                "category_id": category_id,
                "category_name": name,
                "ancestors": [item[2] for item in ordered_ancestors],
                "relevancy": _float_or_none(entry.get("relevancy")),
            }
        )
        seen.add(category_id)
    return parsed


def get_cached_suggestions(
    db: Session,
    tree_id: str,
    query: str,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]] | None:
    """The cached parsed suggestions for one query, or ``None`` when missing/stale."""
    resolved = settings or get_settings()
    key = _suggestion_query_key(query)
    if not key:
        return None
    row = db.scalar(
        select(EbayCategorySuggestion).where(
            EbayCategorySuggestion.category_tree_id == str(tree_id),
            EbayCategorySuggestion.query_key == key,
        )
    )
    if row is None:
        return None
    current = now or utcnow()
    if not _is_fresh(
        row.fetched_at,
        ttl_days=int(resolved.ebay_category_suggestion_ttl_days),
        now=current,
    ):
        return None
    payload = row.payload if isinstance(row.payload, Mapping) else {}
    suggestions = payload.get("suggestions")
    return list(suggestions) if isinstance(suggestions, list) else []


def _store_suggestions(
    db: Session,
    *,
    tree_id: str,
    marketplace_id: str,
    query: str,
    suggestions: list[dict[str, Any]],
) -> EbayCategorySuggestion:
    """Upsert one cached suggestion answer (an empty list is cached too — it is an answer)."""
    key = _suggestion_query_key(query)
    row = db.scalar(
        select(EbayCategorySuggestion).where(
            EbayCategorySuggestion.category_tree_id == str(tree_id),
            EbayCategorySuggestion.query_key == key,
        )
    )
    if row is None:
        row = EbayCategorySuggestion(
            category_tree_id=str(tree_id), query_key=key, marketplace_id=marketplace_id
        )
        db.add(row)
    row.marketplace_id = marketplace_id
    row.payload = {"query": normalise_suggestion_query(query), "suggestions": suggestions}
    row.fetched_at = utcnow()
    return row


def suggest_categories(
    db: Session,
    client: EbayClient,
    query: str,
    *,
    tree_id: str | None = None,
    settings: Settings | None = None,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    """eBay Taxonomy's ``getCategorySuggestions`` for one title, cached per query.

    One metered call per distinct query inside the TTL; a cache hit costs 0 calls. The tree
    id is resolved once (an explicit setting — ``3`` for eBay UK — skips the lookup call).
    """
    text = normalise_suggestion_query(query)
    if not text:
        return []
    resolved = settings or get_settings()
    effective_tree = (tree_id or "").strip() or (resolved.ebay_category_tree_id or "").strip()
    if not effective_tree or effective_tree == "0":
        effective_tree = resolve_tree_id(db, client, settings=resolved)

    if not refresh:
        cached = get_cached_suggestions(db, effective_tree, text, settings=resolved)
        if cached is not None:
            return cached

    payload = _taxonomy_json(
        client,
        CATEGORY_SUGGESTIONS_PATH.format(tree_id=effective_tree),
        params={"q": text},
    )
    suggestions = parse_category_suggestions(payload)
    _store_suggestions(
        db,
        tree_id=effective_tree,
        marketplace_id=resolved.ebay_marketplace_id,
        query=text,
        suggestions=suggestions,
    )
    db.flush()
    logger.info(
        "getCategorySuggestions(%r, tree %s) → %s suggestion(s)",
        text,
        effective_tree,
        len(suggestions),
    )
    return suggestions


def resolve_suggestions(
    db: Session,
    suggestions: Sequence[Mapping[str, Any]],
    *,
    tree_id: str,
    source: str = "ebay_suggestions",
    limit: int = MAX_CATEGORY_CANDIDATES,
    warnings: list[str] | None = None,
) -> list[CategoryCandidate]:
    """Normalise parsed suggestions against the cached tree → runner-up candidates.

    The cached ``ebay_categories`` row is the authority on the breadcrumb and the leaf flag: a
    suggestion whose row is a parent is kept (the UI shows it disabled) but never picked. When
    the local tree has no rows at all, the ancestor names from eBay's payload build the path
    and a clear warning tells the owner to sync the tree in Settings.
    """
    tree = str(tree_id or "").strip()
    if suggestions and tree and cached_category_count(db, tree) == 0 and warnings is not None:
        message = MSG_CATEGORY_TREE_NOT_SYNCED.format(tree_id=tree)
        if message not in warnings:
            warnings.append(message)

    candidates: list[CategoryCandidate] = []
    seen: set[str] = set()
    for raw in suggestions:
        if not isinstance(raw, Mapping):
            continue
        category_id = str(raw.get("category_id") or "").strip()
        name = str(raw.get("category_name") or "").strip()
        if not category_id or not name or category_id in seen:
            continue
        row = get_category_in_tree(db, tree, category_id) if tree else None
        if row is not None:
            display_name = row.name or name
            path = row.full_path or display_name
            selectable = bool(row.is_leaf)
        else:
            ancestors = [
                str(ancestor.get("category_name") or "").strip()
                for ancestor in raw.get("ancestors") or []
                if isinstance(ancestor, Mapping)
            ]
            path = " > ".join([*(part for part in ancestors if part), name])
            display_name = name
            selectable = True
        candidates.append(
            CategoryCandidate(
                category_id=category_id,
                category_name=display_name,
                category_path=path,
                relevancy=_float_or_none(raw.get("relevancy")),
                selectable=selectable,
                source=source,
            )
        )
        seen.add(category_id)

    if any(candidate.relevancy is not None for candidate in candidates):
        # Stable sort: eBay's own ranking still decides ties and missing relevancy.
        candidates.sort(key=lambda candidate: -(candidate.relevancy or 0.0))
    return candidates[: max(1, limit)]


def pick_candidate(candidates: Sequence[CategoryCandidate]) -> CategoryCandidate | None:
    """The top-ranked **selectable leaf** candidate, or ``None`` when only parents remain."""
    for candidate in candidates:
        if candidate.selectable:
            return candidate
    return None


def filter_specifics_to_category(
    constraints: Sequence[AspectConstraint], specifics: Mapping[str, Any]
) -> dict[str, Any]:
    """Keep only the aspects the new leaf lists, plus Brand/MPN.

    A draft written before the category was known carries aspects for *some* category; once
    grounding picks the real leaf, the unrelated ones are dropped so the reviewer sees the new
    category's vocabulary. An empty constraint list (aspects not cached yet) is "nothing to
    filter by" and leaves the draft untouched.
    """
    if not constraints:
        return dict(specifics)
    known = {constraint.name.strip().lower() for constraint in constraints}
    allowed = known | PRESERVED_ASPECT_NAMES
    return {
        key: value for key, value in specifics.items() if str(key).strip().lower() in allowed
    }


# --------------------------------------------------------------------------- #
# Aspect constraints (required / selection-only rules, 0 eBay calls)
def get_category_in_tree(db: Session, tree_id: str, category_id: str) -> EbayCategory | None:
    """One cached category inside a specific tree (the suggestion resolver's lookup)."""
    return db.scalar(
        select(EbayCategory)
        .where(
            EbayCategory.category_tree_id == str(tree_id),
            EbayCategory.category_id == str(category_id),
        )
        .limit(1)
    )


def cached_category_count(db: Session, tree_id: str) -> int:
    """How many ``ebay_categories`` rows exist for one tree (0 = never synced)."""
    return int(
        db.scalar(
            select(func.count())
            .select_from(EbayCategory)
            .where(EbayCategory.category_tree_id == str(tree_id))
        )
        or 0
    )


# --------------------------------------------------------------------------- #
# Category suggestions (eBay Taxonomy getCategorySuggestions, cached per query)
# --------------------------------------------------------------------------- #
def _float_or_none(raw: object) -> float | None:
    """Parse eBay's ``relevancy`` (often a string) to a float, else ``None``."""
    if raw is None:
        return None
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return None


def normalise_suggestion_query(text: str | None) -> str:
    """Collapse whitespace so ``"Mens  Tee "`` and ``"Mens Tee"`` share one cache entry."""
    return " ".join(str(text or "").split()).strip()


def _suggestion_query_key(text: str) -> str:
    """Cache key: the normalised, lower-cased query, capped at the column width."""
    return normalise_suggestion_query(text).lower()[:255]


def suggestion_queries(title: str | None) -> list[str]:
    """The queries to try for one listing title: the full title, then one short fallback.

    The full 72–80 character title is what eBay's relevance engine wants, but a title stuffed
    with size/colour/MPN tail words can return zero suggestions — so one shorter query of the
    first :data:`MAX_FALLBACK_WORDS` significant words is tried before giving up.
    """
    full = normalise_suggestion_query(title)
    if not full:
        return []
    queries = [full]
    words = _WORD_RE.findall(full)
    if len(words) >= 3:
        cut = min(MAX_FALLBACK_WORDS, len(words) - 1)
        short = " ".join(words[:cut])
        if short and short.lower() != full.lower():
            queries.append(short)
    return queries


def _is_fresh(fetched_at: datetime, *, ttl_days: int, now: datetime) -> bool:
    """``True`` when ``fetched_at`` is inside the configured TTL (``ttl_days <= 0`` = never)."""
    if ttl_days <= 0:
        return False
    return fetched_at >= now - timedelta(days=ttl_days)



# --------------------------------------------------------------------------- #
def constraints_for(db: Session, category_id: str) -> list[AspectConstraint]:
    """The cached aspects of one category as immutable constraints.

    An unknown category — or one whose aspects were never looked up — yields ``[]``, which every
    caller reads as "eBay published nothing here". Validation is therefore *skipped* rather than
    blocking a publish on a cache that was never warmed, the same leniency
    :func:`app.services.approval_service.check_category` applies before the taxonomy sync.
    """
    identifier = str(category_id or "").strip()
    if not identifier:
        return []
    constraints: list[AspectConstraint] = []
    for row in get_cached_aspects(db, identifier):
        allowed = tuple(str(raw).strip() for raw in (row.allowed_values or []))
        constraints.append(
            AspectConstraint(
                name=row.aspect_name,
                is_required=bool(row.is_required),
                selection_only=row.aspect_mode is AspectMode.SELECTION_ONLY,
                cardinality=row.cardinality,
                allowed_values=tuple(value for value in allowed if value),
                data_type=row.data_type,
            )
        )
    return constraints


def aspect_constraint(
    constraints: Sequence[AspectConstraint], name: str
) -> AspectConstraint | None:
    """The constraint for ``name`` (case-insensitive — eBay's casing is not stable)."""
    wanted = str(name or "").strip().lower()
    if not wanted:
        return None
    for constraint in constraints:
        if constraint.name.strip().lower() == wanted:
            return constraint
    return None


def _split_values(raw: str) -> list[str]:
    """Split a comma-joined aspect value into its parts (multi-valued aspects are stored flat)."""
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def _allowed_value(aspect: AspectConstraint, value: str) -> str | None:
    """eBay's spelling of ``value`` if the list holds it, else ``None`` (case-insensitive)."""
    wanted = value.strip().lower()
    if not wanted:
        return None
    for allowed in aspect.allowed_values:
        if allowed.strip().lower() == wanted:
            return allowed
    return None


def canonical_value(aspect: AspectConstraint, raw: object) -> str | None:
    """eBay's spelling of one value for a ``SELECTION_ONLY`` aspect, or ``None`` when off-list.

    Case and padding are what a model (or a hurried typist) gets wrong, and eBay matches its list
    exactly — so ``nike `` becomes ``Nike``. A value already on the list keeps its spelling. A
    comma-joined multi-value string is canonicalised part by part only when **every** part is on
    the list, so an unrecognised value is never quietly rewritten into something else.
    """
    if not aspect.selection_only or not aspect.allowed_values:
        return None
    text = str(raw).strip() if raw is not None else ""
    if not text:
        return None
    whole = _allowed_value(aspect, text)
    if whole is not None:
        return whole
    parts = _split_values(text)
    if len(parts) < 2:
        return None
    matched = [_allowed_value(aspect, part) for part in parts]
    if any(value is None for value in matched):
        return None
    return ", ".join(value for value in matched if value is not None)


def canonicalise_specifics(
    constraints: Sequence[AspectConstraint], specifics: Mapping[str, Any]
) -> dict[str, Any]:
    """Rewrite selection-only values to eBay's spelling; every other pair is untouched.

    Never raises and never drops a key: an off-list value is left exactly as written so the
    reviewer can see what they typed — :func:`invalid_selection` is what *blocks* it. A value
    stored as a list (eBay's own ``{aspect: [values]}`` shape) is canonicalised element by
    element and stays a list.
    """
    canonical: dict[str, Any] = dict(specifics)
    for key, value in specifics.items():
        aspect = aspect_constraint(constraints, str(key))
        if aspect is None:
            continue
        if isinstance(value, (list, tuple)):
            canonical[key] = [canonical_value(aspect, item) or item for item in value]
            continue
        replacement = canonical_value(aspect, value)
        if replacement is not None:
            canonical[key] = replacement
    return canonical


def canonicalise_values(
    constraints: Sequence[AspectConstraint], values: Mapping[str, Sequence[str]]
) -> dict[str, list[str]]:
    """List-preserving variant of :func:`canonicalise_specifics` (the payload shape)."""
    canonical: dict[str, list[str]] = {}
    for name, items in values.items():
        aspect = aspect_constraint(constraints, str(name))
        canonical[str(name)] = (
            [canonical_value(aspect, item) or item for item in items]
            if aspect is not None
            else list(items)
        )
    return canonical


def _aspect_values(
    aspect: AspectConstraint,
    specifics: Mapping[str, Any],
    extra_aspects: Mapping[str, str],
) -> list[str]:
    """Every value supplied for one aspect, falling back to the product's own columns.

    ``extra_aspects`` carries the values the dedicated columns already satisfy (``brand`` →
    ``Brand``, ``product_code`` → ``MPN``), so a product whose brand lives in ``products.brand``
    is not asked for an aspect it can already answer. The columns only count when the specifics
    map has nothing for that aspect — a stale aspect must not hide the column's value.

    Any spelling in the aspect's alias group counts (:func:`aspect_alias_names`): a draft holding
    ``MPN: Does not apply`` answers a required ``Manufacturer Part Number``, which is the name
    eBay's list asks for in that leaf category.
    """
    names = aspect_alias_names(aspect.name)
    values: list[str] = []
    for key, raw in specifics.items():
        if str(key).strip().lower() not in names:
            continue
        entries = [str(item) for item in raw] if isinstance(raw, (list, tuple)) else [str(raw)]
        for entry in entries:
            text = entry.strip()
            if not text:
                continue
            if _allowed_value(aspect, text) is not None:
                values.append(text)  # a listed value may legitimately contain a comma
            else:
                values.extend(_split_values(text))
    if values:
        return values
    for key, raw in extra_aspects.items():
        text = str(raw).strip()
        if key.strip().lower() in names and text:
            values.append(text)
    return values


def missing_aspects(
    constraints: Sequence[AspectConstraint],
    specifics: Mapping[str, Any],
    *,
    extra_aspects: Mapping[str, str] | None = None,
) -> list[AspectConstraint]:
    """Every aspect nobody has answered yet (input order, which is required-first)."""
    extras = extra_aspects or {}
    return [
        aspect for aspect in constraints if not _aspect_values(aspect, specifics, extras)
    ]


def missing_required(
    constraints: Sequence[AspectConstraint],
    specifics: Mapping[str, Any],
    *,
    extra_aspects: Mapping[str, str] | None = None,
) -> list[AspectConstraint]:
    """Required aspects nobody has answered yet (input order, which is required-first)."""
    return [
        aspect
        for aspect in missing_aspects(constraints, specifics, extra_aspects=extra_aspects)
        if aspect.is_required
    ]


def invalid_selection(
    constraints: Sequence[AspectConstraint],
    specifics: Mapping[str, Any],
    *,
    extra_aspects: Mapping[str, str] | None = None,
) -> list[tuple[AspectConstraint, tuple[str, ...]]]:
    """``SELECTION_ONLY`` aspects holding at least one value eBay's list does not contain."""
    extras = extra_aspects or {}
    problems: list[tuple[AspectConstraint, tuple[str, ...]]] = []
    for aspect in constraints:
        if not aspect.selection_only or not aspect.allowed_values:
            continue
        off_list = tuple(
            value
            for value in _aspect_values(aspect, specifics, extras)
            if _allowed_value(aspect, value) is None
        )
        if off_list:
            problems.append((aspect, off_list))
    return problems


# --------------------------------------------------------------------------- #
# Value shaping (what eBay receives) and the typed-value checks
def expand_aspect_values(
    aspect: AspectConstraint | None, values: Sequence[str]
) -> list[str]:
    """One aspect's values as eBay reads them, before any placeholder/length repair.

    A ``MULTI`` aspect takes a *list*: a comma- or semicolon-joined string stored flat by the
    review form or the AI draft is split into separate trimmed values (run 9 sent an
    81-character ``Features`` string as one value and eBay answered ``25002``). Every other
    cardinality keeps the value whole. Empties are dropped and duplicates collapse, order kept.
    """
    parts: list[str] = []
    multi = aspect is not None and aspect.cardinality is AspectCardinality.MULTI
    for raw in values:
        text = str(raw).strip()
        if not text:
            continue
        pieces = _MULTI_VALUE_SPLIT_RE.split(text) if multi else [text]
        for piece in pieces:
            cleaned = piece.strip()
            if cleaned:
                parts.append(cleaned)
    return list(dict.fromkeys(parts))


def published_aspect_values(
    aspect: AspectConstraint | None, values: Sequence[str]
) -> list[str]:
    """The values :mod:`app.services.ebay.mapper` puts on the wire for one aspect.

    Three repairs, all local, each one a rejection this app has already paid for:

    * **split** a ``MULTI`` value (:func:`expand_aspect_values`);
    * **drop the "unknown" placeholders** from a *non-required* aspect: eBay documents
      ``Does not apply`` for ``Brand`` / ``MPN`` only, and it is rejected as the value of a typed
      field (``Durability Guarantee`` is a number, ``FCC ID`` is 4–19 alphanumerics) — run 9 lost
      item 25 to three of them. A required aspect keeps its value: that *is* the Brand/MPN pair;
    * **drop anything over** :data:`MAX_ASPECT_VALUE_CHARS` rather than truncating it, because a
      silently shortened value would misdescribe the item. The approval gate refuses such a value
      before a payload is ever built (:func:`overlong_values`).
    """
    expanded = expand_aspect_values(aspect, values)
    if aspect is not None and not aspect.is_required:
        expanded = [value for value in expanded if not is_placeholder_aspect_value(value)]
    return [value for value in expanded if len(value) <= MAX_ASPECT_VALUE_CHARS]


def overlong_values(
    constraints: Sequence[AspectConstraint],
    specifics: Mapping[str, Any],
    *,
    extra_aspects: Mapping[str, str] | None = None,
) -> list[tuple[AspectConstraint, tuple[str, ...]]]:
    """Aspects holding a value longer than :data:`MAX_ASPECT_VALUE_CHARS`.

    Judged **after** ``MULTI`` splitting — the same values the mapper sends — so a comma-joined
    ``Features`` string is measured part by part, which is how it will travel.
    """
    extras = extra_aspects or {}
    problems: list[tuple[AspectConstraint, tuple[str, ...]]] = []
    for aspect in constraints:
        too_long = tuple(
            value
            for value in expand_aspect_values(aspect, _aspect_values(aspect, specifics, extras))
            if len(value) > MAX_ASPECT_VALUE_CHARS
        )
        if too_long:
            problems.append((aspect, too_long))
    return problems


def invalid_numeric(
    constraints: Sequence[AspectConstraint],
    specifics: Mapping[str, Any],
    *,
    extra_aspects: Mapping[str, str] | None = None,
) -> list[tuple[AspectConstraint, tuple[str, ...]]]:
    """``NUMBER`` aspects holding something that is not a number (a placeholder included).

    ``Durability Guarantee`` is free text to eBay's UI but ``aspectDataType: NUMBER`` underneath,
    so ``Does not apply`` is answered ``25002``; this is what names it in the review form instead.
    """
    extras = extra_aspects or {}
    problems: list[tuple[AspectConstraint, tuple[str, ...]]] = []
    for aspect in constraints:
        if not aspect.is_numeric:
            continue
        offenders = tuple(
            value
            for value in expand_aspect_values(aspect, _aspect_values(aspect, specifics, extras))
            if not _is_number(value)
        )
        if offenders:
            problems.append((aspect, offenders))
    return problems


#: What separates the values of a ``MULTI`` aspect when it arrives as one flat string.
_MULTI_VALUE_SPLIT_RE = re.compile(r"[,;]")


def _is_number(value: str) -> bool:
    """``True`` when ``value`` parses as a finite number (``Decimal``: ``1e3`` and ``-2`` fit)."""
    text = str(value or "").strip()
    if not text:
        return False
    try:
        number = Decimal(text)
    except InvalidOperation:
        return False
    return number.is_finite()


def category_cache_stats(db: Session) -> tuple[int, datetime | None]:
    """``(row count, newest fetched_at)`` — the staleness badge in Settings."""
    total = int(db.scalar(select(func.count()).select_from(EbayCategory)) or 0)
    newest = db.scalar(select(func.max(EbayCategory.fetched_at)))
    return total, newest


__all__ = [
    "ASPECT_ALIASES",
    "CATEGORY_SUGGESTIONS_PATH",
    "CATEGORY_TREE_PATH",
    "DEFAULT_SEARCH_LIMIT",
    "DEFAULT_TREE_PATH",
    "ITEM_ASPECTS_PATH",
    "MAX_ASPECT_CATEGORIES",
    "MAX_ASPECT_VALUE_CHARS",
    "MAX_CATEGORY_CANDIDATES",
    "MAX_FALLBACK_WORDS",
    "MAX_SEARCH_LIMIT",
    "MSG_CATEGORY_TREE_NOT_SYNCED",
    "PLACEHOLDER_ASPECT_VALUES",
    "PRESERVED_ASPECT_NAMES",
    "AspectConstraint",
    "AspectSyncResult",
    "CategoryCandidate",
    "CategorySyncResult",
    "aspect_alias_names",
    "aspect_constraint",
    "cached_category_count",
    "canonical_value",
    "canonicalise_specifics",
    "canonicalise_values",
    "category_cache_stats",
    "constraints_for",
    "expand_aspect_values",
    "filter_specifics_to_category",
    "get_cached_aspects",
    "get_cached_suggestions",
    "get_category",
    "get_category_in_tree",
    "invalid_numeric",
    "invalid_selection",
    "is_placeholder_aspect_value",
    "missing_aspects",
    "missing_required",
    "normalise_suggestion_query",
    "overlong_values",
    "parse_category_suggestions",
    "pick_candidate",
    "published_aspect_values",
    "resolve_suggestions",
    "resolve_tree_id",
    "search_categories",
    "suggest_categories",
    "suggestion_queries",
    "sync_categories",
    "sync_category_aspects",
]
