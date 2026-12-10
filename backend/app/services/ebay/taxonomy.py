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

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ValidationAppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import AspectCardinality, AspectMode
from app.models.ebay import EbayCategory, EbayCategoryAspect
from app.services.ebay.auth import OAUTH_SCOPES
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayApiError

logger = get_logger("ebay.taxonomy")

#: The Commerce scope every Taxonomy call needs (see :mod:`app.services.ebay.auth`).
COMMERCE_SCOPE = OAUTH_SCOPES[0]

DEFAULT_TREE_PATH = "/commerce/taxonomy/v1/get_default_category_tree_id"
CATEGORY_TREE_PATH = "/commerce/taxonomy/v1/category_tree/{tree_id}"
ITEM_ASPECTS_PATH = "/commerce/taxonomy/v1/category_tree/{tree_id}/get_item_aspects_for_category"

#: eBay accepts at most 10 category ids per aspect request (PLAN.md §10.4).
MAX_ASPECT_CATEGORIES = 10

#: Default page size for the category picker, and its hard ceiling.
DEFAULT_SEARCH_LIMIT = 25
MAX_SEARCH_LIMIT = 100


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


def _taxonomy_json(
    client: EbayClient,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One Taxonomy call; a 403 becomes the instruction the owner can actually act on.

    Taxonomy is the only part of the app that needs eBay's bare ``api_scope`` grant, so a refresh
    token minted before that scope was added fails here while the publisher keeps working — which
    is exactly the moment a vague "HTTP 403" costs an hour.
    """
    try:
        if body is None:
            return client.get_json(path, params=params)
        return client.post_json(path, body)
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
            body={"category_id": category_id},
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


def category_cache_stats(db: Session) -> tuple[int, datetime | None]:
    """``(row count, newest fetched_at)`` — the staleness badge in Settings."""
    total = int(db.scalar(select(func.count()).select_from(EbayCategory)) or 0)
    newest = db.scalar(select(func.max(EbayCategory.fetched_at)))
    return total, newest


__all__ = [
    "CATEGORY_TREE_PATH",
    "DEFAULT_SEARCH_LIMIT",
    "DEFAULT_TREE_PATH",
    "ITEM_ASPECTS_PATH",
    "MAX_ASPECT_CATEGORIES",
    "MAX_SEARCH_LIMIT",
    "AspectSyncResult",
    "CategorySyncResult",
    "category_cache_stats",
    "get_cached_aspects",
    "get_category",
    "resolve_tree_id",
    "search_categories",
    "sync_categories",
    "sync_category_aspects",
]
