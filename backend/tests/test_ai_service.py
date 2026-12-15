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
from app.services.vision import DEFAULT_SEO_RULES, SEO_RULES_KEY, AspectHint, VisionResult
from app.services.vision.fake import FakeVisionProvider
from app.services.vision.prompts import PROMPT_VERSION
from sqlalchemy import func, select

from ai_factory import seed_product


def session():
    """A fresh session for one service call (the service never commits by itself)."""
    return get_session_factory()()


def generate(product_id: int, *, force: bool = False, provider=None, settings=None):
    """Run one generation in its own transaction, the way an endpoint would."""
    with session() as db:
        product = ai_service.get_product(db, product_id)
        outcome = ai_service.generate_for_product(
            db, product, force=force, provider=provider, settings=settings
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
    assert outcome.provider_calls == 1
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
    assert outcome.product.condition_code == "USED_GOOD"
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
        assert ai_service.calls_today(db) == 1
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
    # 1 first attempt + GEMINI_MAX_RETRIES retries, all of them paid calls.
    assert outcome.provider_calls == get_settings().gemini_max_retries + 1
    assert outcome.product.title is None
    assert len(generation_rows()) == 1
    # A failed attempt never poisons the cache.
    assert cached_generation(seeded.product_id, outcome.generation.input_hash) is None


def test_schema_violation_is_retried_then_succeeds(client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    flaky = FakeVisionProvider(get_settings(), invalid_attempts=1)

    outcome = generate(seeded.product_id, provider=flaky)

    assert outcome.succeeded is True
    assert outcome.provider_calls == 2
    assert outcome.generation.error_code is None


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
