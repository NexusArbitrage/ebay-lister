"""Service contract for the Vision AI listing engine (PLAN.md §5).

Everything here runs against the fake provider, but not against a fake *pipeline*: the
prompt is really rendered, the rules are really enforced, ``ai_generations`` rows are really
written and the cache really short-circuits the second call. Photos come from a real ingest,
so ``build_images`` resolves real ``derived/ai`` files.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.config import get_settings
from app.core.exceptions import ConflictError, ValidationAppError
from app.db.base import get_session_factory
from app.db.enums import AiGenerationStatus, AiTrigger, AspectCardinality, AspectMode
from app.models.ai import AiGeneration
from app.models.ebay import EbayCategoryAspect
from app.models.photo import Photo
from app.services import ai_service, settings_service
from app.services.ebay import metadata, taxonomy
from app.services.vision import DEFAULT_SEO_RULES, SEO_RULES_KEY, AspectHint, VisionResult
from app.services.vision.fake import DEFAULT_PAYLOAD, FakeVisionProvider
from app.services.vision.prompts import PROMPT_VERSION
from sqlalchemy import func, select

from ai_factory import seed_product
from ebay_factory import FakeEbay, make_client, make_settings

PRODUCTS = "/api/v1/products"


def session():
    """A fresh session for one service call (the service never commits by itself)."""
    return get_session_factory()()


def generate(
    product_id: int,
    *,
    force: bool = False,
    provider=None,
    settings=None,
    ebay_client=None,
):
    """Run one generation in its own transaction, the way an endpoint would."""
    with session() as db:
        product = ai_service.get_product(db, product_id)
        outcome = ai_service.generate_for_product(
            db,
            product,
            force=force,
            provider=provider,
            settings=settings,
            ebay_client=ebay_client,
        )
        db.commit()
        db.refresh(product)
        db.refresh(outcome.generation)
        db.expunge(product)
        db.expunge(outcome.generation)
        return outcome


def generation_rows() -> list[AiGeneration]:
    with session() as db:
        return list(db.scalars(select(AiGeneration).order_by(AiGeneration.id)))


def cached_generation(product_id: int, input_hash: str) -> AiGeneration | None:
    with session() as db:
        product = ai_service.get_product(db, product_id)
        return ai_service.find_cached_generation(db, product, input_hash)


# --------------------------------------------------------------------------- #
# Happy path
# --------------------------------------------------------------------------- #
def test_generate_writes_a_successful_generation(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    outcome = generate(seeded.product_id)

    assert outcome.succeeded is True
    assert outcome.cached is False
    # Two calls: the identify pre-pass reads no code off the fake label, so no lookup is made,
    # and the draft itself is the second call.
    assert outcome.provider_calls == 2
    assert outcome.generation.aux_provider_calls == 1
    assert outcome.generation.status is AiGenerationStatus.SUCCESS
    assert outcome.generation.triggered_by is AiTrigger.MANUAL
    assert outcome.generation.provider == "fake"
    assert outcome.generation.prompt_version == PROMPT_VERSION
    assert outcome.generation.photo_count == 1  # the label shot is EXCLUDED, not usable
    assert outcome.generation.photo_ids is not None
    assert len(outcome.generation.input_hash) == 64
    assert outcome.generation.raw_response
    assert outcome.generation.latency_ms is not None
    assert outcome.generation.result is not None

    # The draft was denormalised onto the product, taxonomy included.
    assert (outcome.product.title or "").startswith("Vintage Band Graphic T-Shirt")
    assert outcome.product.description
    assert outcome.product.brand == "Screen Stars"
    assert outcome.product.category_name == "Men's T-Shirts"
    assert outcome.product.item_specifics["Type"] == "T-Shirt"
    # The fake vision model suggests USED_GOOD; the notes state no condition, so the policy
    # normalises the granular guess to plain Used (condition id 3000).
    assert outcome.product.condition_code == "USED_EXCELLENT"
    assert outcome.product.ai_generated_at is not None


def test_second_generation_reuses_the_cached_row(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    first = generate(seeded.product_id)
    second = generate(seeded.product_id)

    assert second.cached is True
    assert second.provider_calls == 0
    assert second.generation.id == first.generation.id
    assert len(generation_rows()) == 1


def test_force_rerolls_and_records_a_second_attempt(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    first = generate(seeded.product_id)
    forced = generate(seeded.product_id, force=True)

    assert forced.cached is False
    assert forced.provider_calls == 1
    assert forced.generation.id != first.generation.id
    assert len(generation_rows()) == 2


def test_changing_the_rules_invalidates_the_cache(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    generate(seeded.product_id)

    with session() as db:
        settings_service.set_value(
            db, SEO_RULES_KEY, {**DEFAULT_SEO_RULES, "title_max_chars": 40}, description="test"
        )
        db.commit()

    fresh = generate(seeded.product_id)

    assert fresh.cached is False
    assert len(fresh.product.title or "") <= 40
    assert len(generation_rows()) == 2


def test_calls_today_counts_attempts_not_products(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    generate(seeded.product_id)
    generate(seeded.product_id)  # cache hit: no new provider call

    with session() as db:
        # One identify call + one draft call, both charged to the single generation row; the
        # second run hits both caches and spends nothing.
        assert ai_service.calls_today(db) == 2
        assert db.scalar(select(func.count()).select_from(AiGeneration)) == 1


# --------------------------------------------------------------------------- #
# Refusals and failures
# --------------------------------------------------------------------------- #
def test_generation_without_usable_photos_is_rejected(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    with session() as db:
        for photo in db.scalars(select(Photo).where(Photo.product_id == seeded.product_id)):
            db.delete(photo)
        db.commit()

    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        with pytest.raises(ValidationAppError) as excinfo:
            ai_service.generate_for_product(db, product)

    assert excinfo.value.code == "NO_PHOTOS"
    assert generation_rows() == []


def test_provider_failure_is_recorded_on_the_generation(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    failing = FakeVisionProvider(get_settings(), error_attempts=99)

    outcome = generate(seeded.product_id, provider=failing)

    assert outcome.succeeded is False
    assert outcome.generation.status is AiGenerationStatus.ERROR
    assert outcome.generation.error_code == "VISION_PROVIDER_ERROR"
    assert outcome.generation.result is None
    # 1 identify call + (1 first attempt + GEMINI_MAX_RETRIES retries), all of them paid.
    assert outcome.provider_calls == 1 + get_settings().gemini_max_retries + 1
    assert outcome.product.title is None
    assert len(generation_rows()) == 1
    # A failed attempt never poisons the cache.
    assert cached_generation(seeded.product_id, outcome.generation.input_hash) is None


def test_schema_violation_is_retried_then_succeeds(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    flaky = FakeVisionProvider(get_settings(), invalid_attempts=1)

    outcome = generate(seeded.product_id, provider=flaky)

    assert outcome.succeeded is True
    assert outcome.provider_calls == 3  # identify + 1 invalid draft + 1 good draft
    assert outcome.generation.error_code is None


def test_transient_503_is_retried_then_succeeds(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    flaky = FakeVisionProvider(get_settings(), transient_attempts=2)

    outcome = generate(seeded.product_id, provider=flaky)

    assert outcome.succeeded is True
    assert outcome.provider_calls == 4  # identify + 2 transient drafts + 1 good draft
    assert outcome.generation.model == flaky.default_model
    assert outcome.generation.error_code is None


def test_fallback_model_takes_over_when_the_primary_keeps_answering_503(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox)
    settings = get_settings().model_copy(
        update={"gemini_fallback_model": "fake-fallback", "gemini_fallback_max_retries": 1}
    )
    # 3 primary attempts (1 + GEMINI_MAX_RETRIES), then the fallback's first attempt fails too.
    flaky = FakeVisionProvider(settings, transient_attempts=4)

    outcome = generate(seeded.product_id, provider=flaky, settings=settings)

    assert outcome.succeeded is True
    assert outcome.provider_calls == 6  # identify + the five draft attempts
    assert outcome.generation.model == "fake-fallback"
    assert outcome.generation.error_code is None
    # ``calls`` counts draft calls only, so the identify pre-pass does not shift the script.
    assert flaky.calls == 5


def test_a_fallback_model_that_also_fails_records_every_paid_attempt(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox)
    settings = get_settings().model_copy(
        update={"gemini_fallback_model": "fake-fallback", "gemini_fallback_max_retries": 1}
    )
    failing = FakeVisionProvider(settings, transient_attempts=99)

    outcome = generate(seeded.product_id, provider=failing, settings=settings)

    assert outcome.succeeded is False
    assert outcome.generation.status is AiGenerationStatus.ERROR
    assert outcome.generation.error_code == "VISION_PROVIDER_ERROR"
    # 1 identify call + ((1 + GEMINI_MAX_RETRIES) on the primary + (1 +
    # GEMINI_FALLBACK_MAX_RETRIES) on the fallback), every one of them a paid call.
    assert outcome.provider_calls == 1 + (settings.gemini_max_retries + 1) + (
        settings.gemini_fallback_max_retries + 1
    )


def test_budget_guard_blocks_the_next_call(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    limited = get_settings().model_copy(update={"gemini_daily_call_budget": 1})

    first = generate(seeded.product_id, settings=limited)
    assert first.succeeded is True

    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        with pytest.raises(ai_service.AiBudgetExceededError) as excinfo:
            ai_service.generate_for_product(db, product, force=True, settings=limited)

    assert excinfo.value.code == "AI_BUDGET_EXCEEDED"
    assert excinfo.value.status_code == 429
    assert excinfo.value.details == {"used": 1, "budget": 1}
    assert len(generation_rows()) == 1


# --------------------------------------------------------------------------- #
# Apply (rollback)
# --------------------------------------------------------------------------- #
def test_apply_generation_refuses_a_failed_attempt(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    failed = generate(
        seeded.product_id, provider=FakeVisionProvider(get_settings(), error_attempts=99)
    )

    with session() as db:
        with pytest.raises(ConflictError) as excinfo:
            ai_service.apply_generation(db, seeded.product_id, failed.generation.id)

    assert excinfo.value.code == "AI_GENERATION_NOT_APPLICABLE"


def test_apply_generation_reenforces_the_current_rules(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    first = generate(seeded.product_id)
    stored = VisionResult.model_validate(first.generation.result)
    assert "vintage" in stored.title.lower()

    # The owner bans a word *after* the draft was stored: an old attempt must not smuggle it
    # back onto the product, but the historical row itself stays untouched.
    with session() as db:
        settings_service.set_value(
            db, SEO_RULES_KEY, {**DEFAULT_SEO_RULES, "banned_words": ["vintage"]}, description="t"
        )
        db.commit()

    with session() as db:
        product, generation = ai_service.apply_generation(
            db, seeded.product_id, first.generation.id
        )
        db.commit()
        assert generation.id == first.generation.id
        assert "vintage" not in (product.title or "").lower()

    assert "vintage" in (generation_rows()[0].result or {}).get("title", "").lower()


def test_generation_keeps_the_bin_quantity_notes_and_price(client, inbox: Path) -> None:
    """The AI pass owns the copy only — metadata saved before it survives generate *and* apply.

    The workflow the editor now allows: bin the item, set its quantity, notes and price on the
    blank draft (*Save draft* sends only those changed fields), then press *Generate AI*. The
    generation overwrites title/description/brand/aspects, and neither the generate path nor
    the re-apply path may touch the storage or money columns.
    """
    seeded = seed_product(client, inbox)
    saved = client.patch(
        f"{PRODUCTS}/{seeded.product_id}",
        json={
            "storage_bin": "BIN-A1",
            "quantity": 4,
            "notes": "came from a house clearance box",
            "price_cents": 2_599,
        },
    )
    assert saved.status_code == 200, saved.text

    outcome = generate(seeded.product_id)

    assert outcome.succeeded is True
    assert outcome.product.title
    assert outcome.product.description
    assert outcome.product.storage_bin == "BIN-A1"
    assert outcome.product.quantity == 4
    assert outcome.product.notes == "came from a house clearance box"
    assert outcome.product.price_cents == 2_599

    # Re-applying the stored result from the history picker must not clobber them either.
    with session() as db:
        product, generation = ai_service.apply_generation(
            db, seeded.product_id, outcome.generation.id
        )
        db.commit()
        assert generation.id == outcome.generation.id
        assert product.storage_bin == "BIN-A1"
        assert product.quantity == 4
        assert product.notes == "came from a house clearance box"
        assert product.price_cents == 2_599


# --------------------------------------------------------------------------- #
# Cache key
# --------------------------------------------------------------------------- #
def test_input_hash_tracks_every_input() -> None:
    base = {
        "prompt_version": "v1",
        "seo_rules": DEFAULT_SEO_RULES,
        "photo_hashes": ["a", "b"],
        "notes": None,
        "product_code": None,
    }
    digest = ai_service.compute_input_hash(**base)

    assert digest == ai_service.compute_input_hash(**base)  # stable
    assert digest != ai_service.compute_input_hash(**{**base, "prompt_version": "v2"})
    assert digest != ai_service.compute_input_hash(**{**base, "photo_hashes": ["b", "a"]})
    assert digest != ai_service.compute_input_hash(**{**base, "notes": "small tear on the cuff"})
    assert digest != ai_service.compute_input_hash(**{**base, "product_code": "774920"})
    assert digest != ai_service.compute_input_hash(**{**base, "category_id": "15687"})
    assert digest != ai_service.compute_input_hash(
        **{**base, "seo_rules": {**DEFAULT_SEO_RULES, "banned_words": ["replica"]}}
    )


def test_input_hash_covers_the_category_aspect_rules() -> None:
    base = {
        "prompt_version": "v1",
        "seo_rules": DEFAULT_SEO_RULES,
        "photo_hashes": ["a", "b"],
        "notes": None,
        "product_code": None,
    }
    brand = AspectHint(
        name="Brand",
        is_required=True,
        selection_only=True,
        allowed_values=("Nike", "Adidas"),
    )

    assert ai_service.compute_input_hash(
        **base, aspect_hints=(brand,)
    ) != ai_service.compute_input_hash(**base)


# --------------------------------------------------------------------------- #
# Category aspect hints (what the AI is told the category requires)
# --------------------------------------------------------------------------- #
def cache_brand_aspect(category_id: str = "15687") -> None:
    """One required, selection-only brand rule — as ``sync_category_aspects`` stores it."""
    with session() as db:
        db.add(
            EbayCategoryAspect(
                category_tree_id="0",
                category_id=category_id,
                aspect_name="Brand",
                is_required=True,
                aspect_mode=AspectMode.SELECTION_ONLY,
                cardinality=AspectCardinality.SINGLE,
                allowed_values=["Nike", "Adidas"],
            )
        )
        db.commit()


def test_a_cached_category_puts_its_aspects_in_the_prompt(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        product.category_id = "15687"
        db.commit()

    cache_brand_aspect()

    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        hints = ai_service.aspect_hints_for(db, product)
        preview = ai_service.preview_prompt(db, product)

    assert [(hint.name, hint.is_required) for hint in hints] == [("Brand", True)]
    assert hints[0].allowed_values == ("Nike", "Adidas")
    assert "Item specifics for this category (eBay's own list):" in preview.rendered.user_prompt
    assert "- Brand (required; use one of: Nike, Adidas)" in preview.rendered.user_prompt


def test_without_a_category_there_are_no_aspect_hints(client, inbox: Path) -> None:
    """Ingest has no category yet, so the first draft is written blind — by design."""
    seeded = seed_product(client, inbox)

    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        assert product.category_id is None
        assert ai_service.aspect_hints_for(db, product) == ()
        preview = ai_service.preview_prompt(db, product)

    assert "Item specifics for this category" not in preview.rendered.user_prompt


def test_apply_result_canonicalises_a_selection_only_aspect(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    cache_brand_aspect()
    result = VisionResult.model_validate(
        {
            "title": "Nike Running Tee",
            "description": "A black running tee.",
            "item_specifics": [
                {"name": "brand", "value": "nike"},
                {"name": "Size", "value": "L"},
            ],
            "confidence": 0.6,
        }
    )

    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        product.category_id = "15687"
        ai_service.apply_result(db, product, result)

        assert product.item_specifics == {"brand": "Nike", "Size": "L"}

        assert product.item_specifics == {"brand": "Nike", "Size": "L"}


# --------------------------------------------------------------------------- #
# P4 guardrails on every generation path
# --------------------------------------------------------------------------- #
def test_cached_generation_is_re_enforced_before_it_is_reapplied(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    first = generate(seeded.product_id)

    # Simulate a cached payload written before the current guardrails existed (or edited by an
    # older release). The input hash still matches, so the cache path is used.
    with session() as db:
        row = db.get(AiGeneration, first.generation.id)
        assert row is not None and row.result is not None
        row.result = {
            **row.result,
            "title": "Replica Vintage Band Tee",
            "description": "Replica tee.\n\nCondition: Excellent\n\nClean throughout.",
        }
        db.commit()

    second = generate(seeded.product_id)

    assert second.cached is True
    assert second.provider_calls == 0
    assert "Replica" not in (second.product.title or "")
    assert "Condition" not in (second.product.description or "")
    assert "Replica" not in (second.product.description or "")


def test_generation_strips_condition_and_packaging_claims(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    provider = FakeVisionProvider(
        payload={
            "title": "Vintage Band Graphic Tee",
            "description": (
                "This is brand new with tags. Comes with the original box. "
                "Good condition, light stain on the cuff."
            ),
            "brand": "Screen Stars",
            "item_specifics": [{"name": "Type", "value": "T-Shirt"}],
            "suggested_condition_code": "USED_GOOD",
            "confidence": 0.7,
        }
    )

    outcome = generate(seeded.product_id, provider=provider)

    assert outcome.succeeded is True
    assert "brand new" not in (outcome.product.description or "").lower()
    assert "box" not in (outcome.product.description or "").lower()
    assert "light stain on the cuff" in (outcome.product.description or "")


def test_generation_strips_accessory_title_clauses_and_fixes_server_ram_form_factor(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox)
    provider = FakeVisionProvider(
        payload={
            "title": (
                "Hynix 16GB DDR4 Laptop Memory SO-DIMM with mount and charger black screen"
            ),
            "description": "Hynix PC4-3200AA-R ECC Registered RDIMM server memory.",
            "brand": "Hynix",
            "item_specifics": [
                {"name": "Form Factor", "value": "SO-DIMM"},
                {"name": "Type", "value": "DDR4 SDRAM"},
            ],
            "suggested_condition_code": "USED_GOOD",
            "confidence": 0.8,
        }
    )

    outcome = generate(seeded.product_id, provider=provider)

    assert outcome.succeeded is True
    title = outcome.product.title or ""
    assert "Laptop" not in title
    assert "SO-DIMM" not in title
    assert "mount" not in title.lower()
    assert "charger" not in title.lower()
    assert "Server Memory" in title
    assert "RDIMM" in title
    assert outcome.product.item_specifics["Form Factor"] == "RDIMM"


# --------------------------------------------------------------------------- #
# Session B: grounded category allocation + same-run aspect/condition fill
# --------------------------------------------------------------------------- #
def gb_ebay(*, sync_tree: bool = True, **fake_kwargs):
    """A fake eBay wired for eBay UK (``EBAY_GB``, tree ``3``), tree cached when asked."""
    settings = make_settings(
        ebay_marketplace_id="EBAY_GB",
        ebay_category_tree_id="3",
        ebay_default_currency="GBP",
    )
    fake = FakeEbay(**fake_kwargs)
    ebay_client = make_client(fake, settings)
    if sync_tree:
        with session() as db:
            taxonomy.sync_categories(db, ebay_client, tree_id="3", settings=settings)
            db.commit()
    return fake, ebay_client, settings


def test_grounding_assigns_the_top_leaf_suggestion_and_stores_candidates(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox)
    fake, ebay_client, settings = gb_ebay()

    outcome = generate(seeded.product_id, settings=settings, ebay_client=ebay_client)

    assert outcome.succeeded is True
    # The top-ranked *leaf* wins; the parent in the middle is kept as a disabled candidate.
    assert outcome.product.category_id == "15687"
    assert outcome.product.category_name == "Men's T-Shirts"
    assert outcome.product.category_path == "Clothing & Accessories > Men's T-Shirts"
    assert outcome.product.category_source == "ai"
    candidates = outcome.product.category_candidates or []
    assert [row["category_id"] for row in candidates] == ["15687", "11450", "15690"]
    assert [row["selectable"] for row in candidates] == [True, False, True]
    assert all(row["source"] == "ebay_suggestions" for row in candidates)

    # eBay UK / tree 3 endpoints and headers.
    assert fake.suggestion_lookups == [
        {"q": "Vintage Band Graphic T-Shirt Black Cotton Short Sleeve Tee"}
    ]
    suggestion_request = next(
        request
        for request in fake.requests
        if request.url.path.endswith("/get_category_suggestions")
    )
    path = "/commerce/taxonomy/v1/category_tree/3/get_category_suggestions"
    assert path in suggestion_request.url.path
    assert suggestion_request.headers.get("x-ebay-c-marketplace-id") == "EBAY_GB"

    # Draft specifics were narrowed to the new leaf (Brand/Size) + Brand/MPN.
    assert set(outcome.product.item_specifics) == {"Brand", "Size"}

    # The fake suggests USED_GOOD and the notes state no condition: the policy normalises it to
    # plain Used, which 15687 permits, so the reviewer gets the override warning and no mapping.
    assert outcome.product.condition_code == "USED_EXCELLENT"
    assert any(
        "USED_GOOD replaced by USED_EXCELLENT" in warning for warning in outcome.warnings
    )
    assert not any("mapped to" in warning for warning in outcome.warnings)
    # Brand was already answered, so no aspect-fill call was spent: the only auxiliary call is
    # the identify pre-pass, and the draft itself is the second call.
    assert outcome.provider_calls == 2
    assert outcome.generation.aux_provider_calls == 1




def test_manual_and_pre_0010_categories_are_preserved(client, inbox: Path) -> None:
    manual = seed_product(client, inbox)
    legacy = seed_product(client, inbox)
    with session() as db:
        manual_product = ai_service.get_product(db, manual.product_id)
        manual_product.category_id = "15690"
        manual_product.category_source = "manual"
        legacy_product = ai_service.get_product(db, legacy.product_id)
        legacy_product.category_id = "15690"
        legacy_product.category_source = None  # pre-0010 row
        db.commit()
    fake, ebay_client, settings = gb_ebay()

    for product_id in (manual.product_id, legacy.product_id):
        for force in (False, True):
            outcome = generate(
                product_id, force=force, settings=settings, ebay_client=ebay_client
            )
            assert outcome.succeeded is True
            assert outcome.product.category_id == "15690"
            assert outcome.product.category_source in ("manual", None)
    # A preserved category costs no suggestion lookup at all.
    assert fake.suggestion_lookups == []


def test_force_rerolls_an_ai_category_only(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        product.category_id = "15690"
        product.category_source = "ai"
        db.commit()
    fake, ebay_client, settings = gb_ebay()

    preserved = generate(seeded.product_id, settings=settings, ebay_client=ebay_client)
    assert preserved.product.category_id == "15690"
    assert fake.suggestion_lookups == []

    rerolled = generate(
        seeded.product_id, force=True, settings=settings, ebay_client=ebay_client
    )
    assert rerolled.product.category_id == "15687"
    assert rerolled.product.category_source == "ai"
    assert len(fake.suggestion_lookups) == 1


def test_long_title_falls_back_to_one_short_query(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    from ebay_factory import CATEGORY_SUGGESTIONS

    full_title = "Vintage Band Graphic T-Shirt Black Cotton Short Sleeve Tee"
    short_query = "Vintage Band Graphic T-Shirt Black Cotton"
    fake, ebay_client, settings = gb_ebay(
        suggestions_by_query={
            full_title.lower(): [],
            short_query.lower(): CATEGORY_SUGGESTIONS,
        }
    )

    outcome = generate(seeded.product_id, settings=settings, ebay_client=ebay_client)

    assert outcome.product.category_id == "15687"
    assert [lookup["q"] for lookup in fake.suggestion_lookups] == [full_title, short_query]
    assert all(
        row["source"] == "ebay_suggestions_fallback"
        for row in outcome.product.category_candidates or []
    )


def test_zero_suggestions_warns_and_leaves_the_category_empty(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    fake, ebay_client, settings = gb_ebay(category_suggestions=[])

    outcome = generate(seeded.product_id, settings=settings, ebay_client=ebay_client)

    assert outcome.succeeded is True
    assert outcome.product.category_id is None
    assert outcome.product.category_candidates == []
    assert ai_service.MSG_NO_CATEGORY_SUGGESTIONS in outcome.warnings
    # Both the full title and the short fallback were tried (and cached as empty).
    assert len(fake.suggestion_lookups) == 2


def test_ebay_suggestion_failure_is_a_warning_not_a_failure(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    _fake, ebay_client, settings = gb_ebay(suggestion_failure_status=403)

    outcome = generate(seeded.product_id, settings=settings, ebay_client=ebay_client)

    assert outcome.succeeded is True
    assert outcome.product.category_id is None
    assert any("Category suggestions are unavailable" in warning for warning in outcome.warnings)


def test_unsynced_tree_warns_and_builds_the_path_from_ancestors(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    fake, ebay_client, settings = gb_ebay(sync_tree=False)

    outcome = generate(seeded.product_id, settings=settings, ebay_client=ebay_client)

    assert outcome.product.category_id == "15687"
    assert outcome.product.category_path == "Clothing & Accessories > Men's T-Shirts"
    assert any(
        taxonomy.MSG_CATEGORY_TREE_NOT_SYNCED.format(tree_id="3") in warning
        for warning in outcome.warnings
    )
    assert len(fake.suggestion_lookups) == 1




def no_brand_payload() -> dict:
    """A draft that answers no required aspect (Brand missing)."""
    return {
        **DEFAULT_PAYLOAD,
        "brand": None,
        "item_specifics": [{"name": "Type", "value": "T-Shirt"}],
    }


def test_aspect_fill_answers_missing_required_aspect_and_counts_aux_budget(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox)
    _fake, ebay_client, settings = gb_ebay()
    provider = FakeVisionProvider(payload=no_brand_payload())

    outcome = generate(
        seeded.product_id, provider=provider, settings=settings, ebay_client=ebay_client
    )

    assert outcome.succeeded is True
    # Only the requested missing aspects are merged; colour/material/type are ignored.
    assert outcome.product.item_specifics == {"Brand": "Nike"}
    assert outcome.generation.aux_provider_calls == 2  # identify pre-pass + aspect fill
    assert outcome.provider_calls == 3
    assert provider.aspect_calls == 1
    with session() as db:
        assert ai_service.calls_today(db) == 3  # main row + the two aux calls


#: A leaf category whose MPN aspect is published under its long name (e.g. cat ``184979``).
MANUFACTURER_PART_NUMBER_ASPECTS = {
    "aspects": [
        {
            "localizedAspectName": "Manufacturer Part Number",
            "aspectConstraint": {
                "aspectRequired": True,
                "aspectMode": "FREE_TEXT",
                "aspectDataType": "STRING",
                "itemToAspectCardinality": "SINGLE",
            },
            "aspectValues": [],
        }
    ]
}


def test_aspect_fill_stores_an_mpn_alias_answer_under_the_requested_name(
    client, inbox: Path
) -> None:
    """The category asks for ``Manufacturer Part Number``; a model answering ``MPN`` still counts.

    Without the alias this answer was dropped by the merge and the same aspect was re-requested —
    the gap the approval gate then refused.
    """
    seeded = seed_product(client, inbox)
    fake, ebay_client, settings = gb_ebay()
    fake.item_aspects = MANUFACTURER_PART_NUMBER_ASPECTS
    provider = FakeVisionProvider(
        aspect_payload={"item_specifics": [{"name": "MPN", "value": "010-02060"}]}
    )

    outcome = generate(
        seeded.product_id, provider=provider, settings=settings, ebay_client=ebay_client
    )

    assert outcome.succeeded is True
    assert outcome.product.item_specifics["Manufacturer Part Number"] == "010-02060"
    assert "MPN" not in outcome.product.item_specifics
    assert outcome.generation.aux_provider_calls == 2  # identify pre-pass + aspect fill
    assert provider.aspect_calls == 1


def test_aspect_fill_provider_failure_degrades_to_a_warning(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    _fake, ebay_client, settings = gb_ebay()
    provider = FakeVisionProvider(payload=no_brand_payload(), aspect_error_attempts=99)

    outcome = generate(
        seeded.product_id, provider=provider, settings=settings, ebay_client=ebay_client
    )

    assert outcome.succeeded is True
    assert "Brand" not in outcome.product.item_specifics
    assert outcome.generation.aux_provider_calls == 1 + settings.gemini_max_retries + 1
    assert any("Aspect auto-fill failed" in warning for warning in outcome.warnings)
    with session() as db:
        assert ai_service.calls_today(db) == 1 + 1 + settings.gemini_max_retries + 1


def test_aspect_fill_is_skipped_when_the_budget_is_spent(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    _fake, ebay_client, settings = gb_ebay()
    limited = settings.model_copy(update={"gemini_daily_call_budget": 1})
    provider = FakeVisionProvider(payload=no_brand_payload())

    outcome = generate(
        seeded.product_id, provider=provider, settings=limited, ebay_client=ebay_client
    )

    assert outcome.succeeded is True
    assert outcome.generation.aux_provider_calls == 0
    assert outcome.provider_calls == 1
    assert provider.aspect_calls == 0
    assert any("budget is exhausted" in warning for warning in outcome.warnings)


def test_reconcile_condition_maps_to_allowed_grades() -> None:
    options = [
        metadata.ConditionOption(condition_id=1000, condition_code="NEW", label="New"),
        metadata.ConditionOption(condition_id=3000, condition_code="USED_EXCELLENT", label="Used"),
    ]

    assert ai_service.reconcile_condition("USED_GOOD", options) == ("USED_EXCELLENT", True)
    assert ai_service.reconcile_condition("NEW", options) == ("NEW", False)
    assert ai_service.reconcile_condition("FOR_PARTS", options) == ("USED_EXCELLENT", True)
    assert ai_service.reconcile_condition("USED_GOOD", []) == ("USED_GOOD", False)


def test_cache_hit_spends_zero_ebay_calls_and_keeps_a_manual_category(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox)
    fake, ebay_client, settings = gb_ebay()
    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        product.category_id = "15687"
        product.category_source = "manual"
        taxonomy.sync_category_aspects(
            db, ebay_client, ["15687"], tree_id="3", settings=settings
        )
        db.commit()

    first = generate(seeded.product_id, settings=settings, ebay_client=ebay_client)

    assert first.succeeded is True
    assert first.cached is False
    assert first.product.category_id == "15687"
    assert first.product.category_source == "manual"
    requests_after_first = len(fake.requests)

    second = generate(seeded.product_id, settings=settings, ebay_client=ebay_client)

    assert second.cached is True
    assert second.provider_calls == 0
    assert len(fake.requests) == requests_after_first
    assert second.product.category_id == "15687"
    assert second.product.category_source == "manual"


# --------------------------------------------------------------------------- #
# Condition policy (PLAN.md §5 / D17): notes decide, everything else is plain Used
# --------------------------------------------------------------------------- #
def condition_payload(code: str | None) -> dict:
    """The default fake answer with one condition grade, so the policy can be driven."""
    return {**DEFAULT_PAYLOAD, "suggested_condition_code": code}


def test_a_new_condition_in_the_notes_reaches_the_product(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox, notes="condition: new, unworn with tags")
    _fake, ebay_client, settings = gb_ebay()

    outcome = generate(seeded.product_id, settings=settings, ebay_client=ebay_client)

    # The notes said new, so the model's USED_GOOD guess is overridden — and 15687 permits NEW.
    assert outcome.product.condition_code == "NEW"
    assert any("USED_GOOD replaced by NEW" in warning for warning in outcome.warnings)
    assert not any("mapped to" in warning for warning in outcome.warnings)


def test_a_photo_only_new_guess_becomes_plain_used_with_a_warning(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox)
    _fake, ebay_client, settings = gb_ebay()
    provider = FakeVisionProvider(payload=condition_payload("NEW"))

    outcome = generate(
        seeded.product_id, provider=provider, settings=settings, ebay_client=ebay_client
    )

    # Photos alone can never make an item new: the grade is dropped to eBay's plain "Used".
    assert outcome.product.condition_code == "USED_EXCELLENT"
    assert any(
        "Condition NEW replaced by USED_EXCELLENT" in warning for warning in outcome.warnings
    )
    assert not any("mapped to" in warning for warning in outcome.warnings)


def test_a_for_parts_guess_stands_when_the_notes_are_silent(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    _fake, ebay_client, settings = gb_ebay()
    provider = FakeVisionProvider(payload=condition_payload("FOR_PARTS_OR_NOT_WORKING"))

    outcome = generate(
        seeded.product_id, provider=provider, settings=settings, ebay_client=ebay_client
    )

    assert outcome.product.condition_code == "FOR_PARTS_OR_NOT_WORKING"
    assert not any("replaced by" in warning for warning in outcome.warnings)


def test_a_granular_guess_is_normalised_to_plain_used_when_the_notes_are_silent(
    client, inbox: Path
) -> None:
    seeded = seed_product(client, inbox)
    _fake, ebay_client, settings = gb_ebay()
    provider = FakeVisionProvider(payload=condition_payload("USED_GOOD"))

    outcome = generate(
        seeded.product_id, provider=provider, settings=settings, ebay_client=ebay_client
    )

    assert outcome.product.condition_code == "USED_EXCELLENT"
    assert any(
        "USED_GOOD replaced by USED_EXCELLENT" in warning for warning in outcome.warnings
    )


def test_a_manual_condition_is_never_rewritten_by_the_policy(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox, notes="condition: new")
    _fake, ebay_client, settings = gb_ebay()
    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        product.condition_code = "USED_GOOD"
        db.commit()

    outcome = generate(seeded.product_id, settings=settings, ebay_client=ebay_client)

    assert outcome.product.condition_code == "USED_GOOD"


def test_the_re_apply_path_uses_the_policy_as_well(client, inbox: Path) -> None:
    """``apply_result`` is also the cache-reuse path, so it must not trust the suggestion."""
    seeded = seed_product(client, inbox, notes="small repair at the left cuff")
    result = VisionResult.model_validate(condition_payload("NEW"))

    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        ai_service.apply_result(db, product, result)

        assert product.condition_code == "USED_EXCELLENT"


def test_the_re_apply_path_honours_a_new_condition_in_the_notes(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox, notes="brand new in sealed box")
    result = VisionResult.model_validate(condition_payload("USED_GOOD"))

    with session() as db:
        product = ai_service.get_product(db, seeded.product_id)
        ai_service.apply_result(db, product, result)

        assert product.condition_code == "NEW"
