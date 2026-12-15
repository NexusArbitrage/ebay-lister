"""Session B: eBay Taxonomy category suggestions, leaf resolution and aspect filtering.

Everything here talks to the fake eBay transport (``tests/ebay_factory.py``), so the suite
stays offline while exercising the real request paths: eBay UK (``EBAY_GB``, category tree
``3``), the per-query ``ebay_category_suggestions`` cache with its 30-day TTL, and the
cached-tree normalisation that marks parent categories unselectable.
"""

from __future__ import annotations

from datetime import timedelta

from app.db.base import utcnow
from app.models.ebay import EbayCategorySuggestion
from app.services.ebay import taxonomy
from app.services.vision import AspectHint
from app.services.vision.prompts import render_aspect_fill_prompt
from sqlalchemy import select

from ebay_factory import CATEGORY_SUGGESTIONS, FakeEbay, make_client, make_settings


def gb_settings(**overrides):
    """Settings pinned to eBay UK (``EBAY_GB``) and category tree ``3``."""
    return make_settings(
        ebay_marketplace_id="EBAY_GB",
        ebay_category_tree_id="3",
        ebay_default_currency="GBP",
        **overrides,
    )


def sync_gb_tree(db, ebay_client, settings) -> None:
    """Flatten the fake tree into ``ebay_categories`` rows for tree ``3``."""
    taxonomy.sync_categories(db, ebay_client, tree_id="3", settings=settings)
    db.commit()


# --------------------------------------------------------------------------- #
# Query shaping and parsing
# --------------------------------------------------------------------------- #
def test_suggestion_queries_try_the_full_title_then_one_short_fallback() -> None:
    title = "Vintage 1994 Band Graphic T-Shirt Black Cotton Mens Size L / XL"

    queries = taxonomy.suggestion_queries(title)

    assert queries == [title, "Vintage 1994 Band Graphic T-Shirt Black"]


def test_suggestion_queries_need_at_least_three_words_for_a_fallback() -> None:
    assert taxonomy.suggestion_queries("Red Mug") == ["Red Mug"]
    assert taxonomy.suggestion_queries("") == []


def test_parse_category_suggestions_reads_ancestors_relevancy_and_skips_junk() -> None:
    parsed = taxonomy.parse_category_suggestions(
        {
            "categorySuggestions": [
                *CATEGORY_SUGGESTIONS,
                CATEGORY_SUGGESTIONS[0],  # duplicate id
                {"category": {"categoryId": "", "categoryName": "Nameless"}},
                {"category": {"categoryName": "No id"}},
                "not-an-object",
            ]
        }
    )

    assert [row["category_id"] for row in parsed] == ["15687", "11450", "15690"]
    first = parsed[0]
    assert first["category_name"] == "Men's T-Shirts"
    assert first["ancestors"] == [
        {"category_id": "11450", "category_name": "Clothing & Accessories"}
    ]
    assert first["relevancy"] == 1.0


# --------------------------------------------------------------------------- #
# Aspects transport: GET ?category_id=... (a POST is eBay 400 "2004: Invalid request")
# --------------------------------------------------------------------------- #
def test_sync_category_aspects_gets_tree_3_with_category_id_query_param(db_session) -> None:
    settings = gb_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    result = taxonomy.sync_category_aspects(db_session, ebay_client, ["15687"], settings=settings)

    assert result.tree_id == "3"
    assert result.per_category == {"15687": 2}
    aspect_requests = [
        request
        for request in fake.requests
        if request.url.path.endswith("/get_item_aspects_for_category")
    ]
    assert len(aspect_requests) == 1
    request = aspect_requests[0]
    assert request.method == "GET"
    assert request.url.path == (
        "/commerce/taxonomy/v1/category_tree/3/get_item_aspects_for_category"
    )
    assert dict(request.url.params) == {"category_id": "15687"}
    assert request.content == b""
    assert request.headers.get("x-ebay-c-marketplace-id") == "EBAY_GB"


# --------------------------------------------------------------------------- #
# Cache: one metered getCategorySuggestions call per query inside the TTL
# --------------------------------------------------------------------------- #
def test_suggest_categories_uses_tree_3_and_caches_per_normalised_query(db_session) -> None:
    settings = gb_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    first = taxonomy.suggest_categories(
        db_session, ebay_client, "Mens T-Shirts", settings=settings
    )
    db_session.commit()

    assert [row["category_id"] for row in first] == ["15687", "11450", "15690"]
    assert fake.suggestion_lookups == [{"q": "Mens T-Shirts"}]
    request = next(
        request
        for request in fake.requests
        if request.url.path.endswith("/get_category_suggestions")
    )
    assert "/commerce/taxonomy/v1/category_tree/3/get_category_suggestions" in request.url.path
    assert request.headers.get("x-ebay-c-marketplace-id") == "EBAY_GB"

    row = db_session.scalar(select(EbayCategorySuggestion))
    assert row is not None
    assert row.marketplace_id == "EBAY_GB"
    assert row.category_tree_id == "3"
    assert row.query_key == "mens t-shirts"

    # Whitespace/case differences hit the cache: 0 further calls.
    again = taxonomy.suggest_categories(
        db_session, ebay_client, "  mens   t-shirts ", settings=settings
    )
    assert again == first
    assert len(fake.suggestion_lookups) == 1

    # A different query is a different question.
    taxonomy.suggest_categories(db_session, ebay_client, "Mens Jeans", settings=settings)
    assert len(fake.suggestion_lookups) == 2


def test_suggestion_cache_expires_after_the_ttl(db_session) -> None:
    settings = gb_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    taxonomy.suggest_categories(db_session, ebay_client, "Mens T-Shirts", settings=settings)
    db_session.commit()
    row = db_session.scalar(select(EbayCategorySuggestion))
    assert row is not None
    row.fetched_at = utcnow() - timedelta(days=31)
    db_session.commit()

    taxonomy.suggest_categories(db_session, ebay_client, "Mens T-Shirts", settings=settings)

    assert len(fake.suggestion_lookups) == 2


def test_ttl_zero_disables_the_suggestion_cache(db_session) -> None:
    settings = gb_settings(ebay_category_suggestion_ttl_days=0)
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    taxonomy.suggest_categories(db_session, ebay_client, "Mens T-Shirts", settings=settings)
    taxonomy.suggest_categories(db_session, ebay_client, "Mens T-Shirts", settings=settings)

    assert len(fake.suggestion_lookups) == 2


# --------------------------------------------------------------------------- #
# Resolution against the cached tree
# --------------------------------------------------------------------------- #
def test_resolve_suggestions_marks_parents_and_picks_the_top_leaf(db_session) -> None:
    settings = gb_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)
    sync_gb_tree(db_session, ebay_client, settings)
    raw = taxonomy.parse_category_suggestions({"categorySuggestions": CATEGORY_SUGGESTIONS})

    candidates = taxonomy.resolve_suggestions(
        db_session, raw, tree_id="3", limit=taxonomy.MAX_CATEGORY_CANDIDATES
    )

    assert [candidate.category_id for candidate in candidates] == ["15687", "11450", "15690"]
    assert [candidate.selectable for candidate in candidates] == [True, False, True]
    assert candidates[0].category_path == "Clothing & Accessories > Men's T-Shirts"
    assert candidates[0].relevancy == 1.0
    picked = taxonomy.pick_candidate(candidates)
    assert picked is not None
    assert picked.category_id == "15687"
    assert picked.as_dict()["source"] == "ebay_suggestions"


def test_resolve_suggestions_warns_when_the_tree_is_not_cached(db_session) -> None:
    raw = taxonomy.parse_category_suggestions({"categorySuggestions": CATEGORY_SUGGESTIONS})
    warnings: list[str] = []

    candidates = taxonomy.resolve_suggestions(db_session, raw, tree_id="3", warnings=warnings)

    assert taxonomy.cached_category_count(db_session, "3") == 0
    assert warnings == [taxonomy.MSG_CATEGORY_TREE_NOT_SYNCED.format(tree_id="3")]
    # The ancestor names from eBay's payload still build a readable path.
    assert candidates[0].category_path == "Clothing & Accessories > Men's T-Shirts"
    assert candidates[0].selectable is True


def test_resolve_suggestions_returns_none_pick_for_parents_only(db_session) -> None:
    settings = gb_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)
    sync_gb_tree(db_session, ebay_client, settings)
    raw = taxonomy.parse_category_suggestions(
        {"categorySuggestions": [CATEGORY_SUGGESTIONS[1]]}
    )

    candidates = taxonomy.resolve_suggestions(db_session, raw, tree_id="3")

    assert [candidate.selectable for candidate in candidates] == [False]
    assert taxonomy.pick_candidate(candidates) is None


# --------------------------------------------------------------------------- #
# Aspect filtering and the aspect-fill prompt
# --------------------------------------------------------------------------- #
def test_filter_specifics_to_category_keeps_known_aspects_and_brand_mpn() -> None:
    constraints = [
        taxonomy.AspectConstraint(name="Brand", is_required=True),
        taxonomy.AspectConstraint(name="Size"),
    ]
    specifics = {
        "Brand": "Screen Stars",
        "Size": "L",
        "MPN": "774920",
        "Type": "T-Shirt",
        "Colour": "Black",
    }

    filtered = taxonomy.filter_specifics_to_category(constraints, specifics)

    assert filtered == {"Brand": "Screen Stars", "Size": "L", "MPN": "774920"}
    # No cached aspects is "nothing to filter by": keep the draft's specifics untouched.
    assert taxonomy.filter_specifics_to_category([], specifics) == specifics


def test_render_aspect_fill_prompt_lists_missing_aspects_with_allowed_values() -> None:
    prompt = render_aspect_fill_prompt(
        title="Vintage Band Graphic T-Shirt",
        description="Black cotton tee.",
        brand="Screen Stars",
        product_code="774920",
        item_specifics={"Size": "L"},
        aspect_hints=(
            AspectHint(
                name="Brand",
                is_required=True,
                selection_only=True,
                allowed_values=("Nike", "Adidas"),
            ),
            AspectHint(name="Colour"),
        ),
    )

    assert "- Brand (required; use one of: Nike, Adidas)" in prompt.user_prompt
    assert "- Colour (optional)" in prompt.user_prompt
    assert "- Size: L" in prompt.user_prompt
    assert "Listing title: Vintage Band Graphic T-Shirt" in prompt.user_prompt
    assert "Brand: Screen Stars" in prompt.user_prompt
    assert "Product code (MPN): 774920" in prompt.user_prompt
    assert prompt.prompt_version == "v1"
    assert set(prompt.response_schema["properties"]) == {"item_specifics"}
