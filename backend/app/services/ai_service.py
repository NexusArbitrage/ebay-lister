"""The Vision AI listing engine: photos + rules → a reviewable draft (PLAN.md §5).

Responsibilities, in the order they happen:

1. **Collect** the usable photos of a product (primary first, capped at
   ``GEMINI_MAX_IMAGES``) and the ``ai/`` copies the ingestion pipeline produced.
2. **Render** the prompt from the active ``prompt_templates`` row and the live
   ``listing.seo_rules`` (see :mod:`app.services.vision.prompts`).
3. **Reuse** a previous ``SUCCESS`` generation when nothing that feeds the prompt changed —
   the SHA-256 input hash covers prompt version, rules, photo order/digests, notes and
   product code, so ``force`` is only needed to re-roll the creativity.
4. **Call** the provider (retries live inside the adapter) and **enforce** the rules that
   must not be left to the model.
5. **Persist** the audit trail — ``ai_generations`` keeps the raw response, latency, tokens
   and either the result or the error — and denormalise the accepted fields onto
   ``products``.

The session is never committed here: endpoints (and the job worker) own the transaction.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError, ConflictError, NotFoundError, ValidationAppError
from app.core.logging import get_logger
from app.core.paths import DataPaths, get_data_paths
from app.db.base import utcnow
from app.db.enums import AiGenerationStatus, AiTrigger, PhotoStatus
from app.models.ai import AiGeneration
from app.models.ebay import EbayCategory
from app.models.photo import Photo
from app.models.product import Product
from app.services import image_service, prompt_service, settings_service
from app.services.ebay import taxonomy
from app.services.vision import (
    AspectHint,
    ImageInput,
    ListingContext,
    RenderedPrompt,
    VisionError,
    VisionProvider,
    VisionRequest,
    VisionResult,
    enforce_listing_rules,
    get_vision_provider,
    render_prompt,
    summarise_images,
)

logger = get_logger("ai")

#: Photos a listing may be generated from: everything that survived ingestion and was not
#: explicitly excluded. ``ORPHAN`` photos belong to no product at all.
USABLE_PHOTO_STATUSES = (
    PhotoStatus.INGESTED,
    PhotoStatus.UPLOADED,
    PhotoStatus.UPLOAD_FAILED,
)

#: ``ai_generations.raw_response`` is an audit aid, not a data store.
RAW_RESPONSE_LIMIT = 65_536

#: Upper bound for one ``POST /api/v1/ai/jobs`` batch (each product is a paid call).
MAX_JOB_PRODUCTS = 20

#: Statuses that consumed a provider call today (the budget counts real attempts).
BUDGET_STATUSES = (AiGenerationStatus.SUCCESS, AiGenerationStatus.ERROR)


class AiBudgetExceededError(AppError):
    """Today's ``GEMINI_DAILY_CALL_BUDGET`` is spent."""

    code = "AI_BUDGET_EXCEEDED"
    status_code = 429
    message = (
        "The daily vision budget is exhausted. Raise GEMINI_DAILY_CALL_BUDGET or try again "
        "after midnight UTC."
    )


@dataclass(frozen=True, slots=True)
class GenerateOutcome:
    """What one :func:`generate_for_product` call produced."""

    generation: AiGeneration
    product: Product
    cached: bool
    provider_calls: int

    @property
    def succeeded(self) -> bool:
        return self.generation.status is AiGenerationStatus.SUCCESS


@dataclass(frozen=True, slots=True)
class PromptPreview:
    """A rendered prompt with the photos it refers to (no provider call)."""

    rendered: RenderedPrompt
    seo_rules: dict[str, Any]
    photo_ids: list[int]


# --------------------------------------------------------------------------- #
# Look-ups
# --------------------------------------------------------------------------- #
def get_product(db: Session, product_id: int) -> Product:
    product = db.get(Product, product_id)
    if product is None:
        raise NotFoundError(
            f"Product {product_id} does not exist.", details={"product_id": product_id}
        )
    return product


def usable_photos(db: Session, product: Product, settings: Settings | None = None) -> list[Photo]:
    """Photos eligible for a listing, in the reviewer's order, capped by ``GEMINI_MAX_IMAGES``.

    Ordering is ``(sort_index, id)`` — the same order the review queue shows and the eBay
    mapper publishes — and the QR label shot is always excluded because it can never be
    part of a listing.
    """
    settings = settings or get_settings()
    limit = max(1, settings.gemini_max_images)
    photos = db.scalars(
        select(Photo)
        .where(
            Photo.product_id == product.id,
            Photo.status.in_(USABLE_PHOTO_STATUSES),
            Photo.is_qr_boundary.is_(False),
        )
        .order_by(Photo.sort_index, Photo.id)
        .limit(limit)
    )
    return list(photos)


def image_input(paths: DataPaths, photo: Photo) -> ImageInput:
    """Prefer the ``ai/`` copy the pipeline downscaled; fall back to the archived original."""
    ai_path = image_service.ai_file(paths, photo.id)
    if ai_path.exists():
        return ImageInput(photo_id=photo.id, path=ai_path)
    return ImageInput(
        photo_id=photo.id, path=image_service.processed_file(paths, photo.stored_path)
    )


def build_images(photos: Sequence[Photo], paths: DataPaths | None = None) -> tuple[ImageInput, ...]:
    """One :class:`ImageInput` per photo, in the order they will be sent."""
    paths = paths or get_data_paths()
    return tuple(image_input(paths, photo) for photo in photos)


def aspect_hints_for(db: Session, product: Product) -> tuple[AspectHint, ...]:
    """The picked category's aspect requirements, for the prompt (0 eBay calls).

    Empty when no category is chosen or its aspects were never cached: the first ingest of a
    photo set has no category at all, so that draft is generated blind and re-generated once the
    operator picks a leaf category (opening the review form is what warms the cache, so the
    re-generation still costs no eBay call).
    """
    return tuple(
        AspectHint(
            name=constraint.name,
            is_required=constraint.is_required,
            selection_only=constraint.selection_only,
            allowed_values=constraint.allowed_values,
        )
        for constraint in taxonomy.constraints_for(db, product.category_id or "")
    )


def build_context(
    db: Session,
    product: Product,
    photos: Sequence[Photo],
    seo_rules: dict[str, Any],
) -> ListingContext:
    """Assemble the non-photo half of the prompt, including the category's aspect rules."""
    return ListingContext(
        sku_code=product.sku_code,
        seo_rules=seo_rules,
        notes=product.notes,
        product_code=product.product_code,
        category_hints=(product.category_name,) if product.category_name else (),
        photo_count=len(photos),
        aspect_hints=aspect_hints_for(db, product),
    )


def compute_input_hash(
    *,
    prompt_version: str,
    seo_rules: dict[str, Any],
    photo_hashes: Sequence[str],
    notes: str | None,
    product_code: str | None,
    aspect_hints: Sequence[AspectHint] = (),
) -> str:
    """SHA-256 over everything that can change the requested draft.

    Editing ``listing.seo_rules``, adding/reordering photos, changing the notes or the product
    code, picking a category whose aspect list differs, or bumping ``PROMPT_VERSION`` all produce
    a new hash — which is what makes "regenerate" meaningful and the cache safe. Only the
    aspects' *rules* are hashed (name, required, selection-only, allowed values): the values eBay
    publishes are what change the prompt, not the moment they were fetched.
    """
    payload = {
        "prompt_version": prompt_version,
        "seo_rules": seo_rules,
        "photos": list(photo_hashes),
        "notes": (notes or "").strip(),
        "product_code": (product_code or "").strip(),
        "aspects": [hint.as_dict() for hint in aspect_hints],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def find_cached_generation(db: Session, product: Product, input_hash: str) -> AiGeneration | None:
    """Newest successful generation for the same inputs, if any."""
    return db.scalar(
        select(AiGeneration)
        .where(
            AiGeneration.product_id == product.id,
            AiGeneration.input_hash == input_hash,
            AiGeneration.status == AiGenerationStatus.SUCCESS,
        )
        .order_by(AiGeneration.created_at.desc(), AiGeneration.id.desc())
        .limit(1)
    )


def list_generations(db: Session, product_id: int) -> list[AiGeneration]:
    """Every attempt for one product, newest first."""
    get_product(db, product_id)
    return list(
        db.scalars(
            select(AiGeneration)
            .where(AiGeneration.product_id == product_id)
            .order_by(AiGeneration.created_at.desc(), AiGeneration.id.desc())
        )
    )


# --------------------------------------------------------------------------- #
# Budget
# --------------------------------------------------------------------------- #
def calls_today(db: Session, *, now: datetime | None = None) -> int:
    """Provider calls recorded since 00:00 UTC today (successes and failures)."""
    start = (now or utcnow()).replace(hour=0, minute=0, second=0, microsecond=0)
    total = db.scalar(
        select(func.count())
        .select_from(AiGeneration)
        .where(
            AiGeneration.created_at >= start,
            AiGeneration.status.in_(BUDGET_STATUSES),
        )
    )
    return int(total or 0)


def ensure_budget(db: Session, settings: Settings | None = None) -> None:
    """Refuse to start a new call once today's budget is spent (``<= 0`` disables it)."""
    settings = settings or get_settings()
    budget = settings.gemini_daily_call_budget
    if budget <= 0:
        return
    used = calls_today(db)
    if used >= budget:
        raise AiBudgetExceededError(details={"used": used, "budget": budget})


# --------------------------------------------------------------------------- #
# Prompt preview
# --------------------------------------------------------------------------- #
def preview_prompt(
    db: Session,
    product: Product,
    *,
    seo_rules: dict[str, Any] | None = None,
    notes: str | None = None,
    product_code: str | None = None,
    settings: Settings | None = None,
) -> PromptPreview:
    """Render the exact prompt a generation would send — without calling the model.

    ``seo_rules`` overrides the stored rule set and ``notes`` / ``product_code`` override the
    product columns, so the Settings editor can show the effect of a proposed change before
    it is saved.
    """
    settings = settings or get_settings()
    rules = settings_service.seo_rules(db) if seo_rules is None else seo_rules
    photos = usable_photos(db, product, settings)
    context = build_context(db, product, photos, rules)
    overrides: dict[str, Any] = {}
    if notes is not None:
        overrides["notes"] = notes
    if product_code is not None:
        overrides["product_code"] = product_code
    if overrides:
        context = replace(context, **overrides)

    rendered = render_prompt(prompt_service.active_template(db), context)
    return PromptPreview(
        rendered=rendered, seo_rules=rules, photo_ids=[photo.id for photo in photos]
    )


# --------------------------------------------------------------------------- #
# Applying a result to the product
# --------------------------------------------------------------------------- #
def _match_category(db: Session, category_id: str | None) -> EbayCategory | None:
    """Resolve a model-suggested category id against the cached eBay taxonomy."""
    if not category_id:
        return None
    return db.scalar(
        select(EbayCategory)
        .where(EbayCategory.category_id == category_id)
        .order_by(EbayCategory.fetched_at.desc())
        .limit(1)
    )


def apply_result(db: Session, product: Product, result: VisionResult) -> None:
    """Copy an accepted :class:`VisionResult` onto the product row.

    Copy fields are overwritten (the draft *is* the model's text), taxonomy is only taken
    from the suggestion when it resolves to a cached category, and the condition is set
    only when the owner has not chosen one yet — a human decision always wins.
    """
    product.title = result.title
    product.description = result.description
    product.brand = result.brand
    product.item_specifics = dict(result.item_specifics)

    if result.category_suggestion:
        product.category_name = result.category_suggestion
    category = _match_category(db, result.suggested_category_id)
    if category is not None:
        product.category_id = category.category_id
        product.category_path = category.full_path
        product.category_name = category.full_path or category.name

    # eBay only accepts its own spelling for a selection-only aspect. Canonicalising here means a
    # model that answers "nike" still produces an approvable draft — but an off-list value is
    # kept as written, because ``approval_service`` is what must show the reviewer the problem.
    constraints = taxonomy.constraints_for(db, product.category_id or "")
    if constraints:
        product.item_specifics = taxonomy.canonicalise_specifics(
            constraints, product.item_specifics
        )

    if not (product.condition_code or "").strip() and result.suggested_condition_code:
        product.condition_code = result.suggested_condition_code

    product.ai_generated_at = utcnow()
    db.flush()


def _record_failure(db: Session, generation: AiGeneration, exc: VisionError) -> None:
    """Persist a failed attempt so the UI can explain it and the budget stays honest."""
    generation.status = AiGenerationStatus.ERROR
    generation.error_code = exc.code
    generation.error_message = str(exc)[:2000]
    db.flush()
    logger.warning("Generation %s failed (%s): %s", generation.id, exc.code, exc)


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #
def generate_for_product(
    db: Session,
    product: Product,
    *,
    force: bool = False,
    provider: VisionProvider | None = None,
    settings: Settings | None = None,
    paths: DataPaths | None = None,
    trigger: AiTrigger = AiTrigger.MANUAL,
) -> GenerateOutcome:
    """Draft (or re-draft) the listing for one product.

    Returns an outcome instead of raising on provider failure: the ``ai_generations`` row is
    the record of what happened, and the caller decides the HTTP status from
    ``outcome.succeeded``. Expected *caller* problems (unknown product, no photos, budget)
    still raise, because nothing should be written in those cases.
    """
    settings = settings or get_settings()
    paths = paths or get_data_paths()
    provider = provider or get_vision_provider(settings)

    photos = usable_photos(db, product, settings)
    if not photos:
        raise ValidationAppError(
            "This product has no usable photos yet — ingest photos before generating a listing.",
            code="NO_PHOTOS",
            details={"product_id": product.id},
        )

    rules = settings_service.seo_rules(db)
    context = build_context(db, product, photos, rules)
    rendered = render_prompt(prompt_service.active_template(db), context)
    input_hash = compute_input_hash(
        prompt_version=rendered.prompt_version,
        seo_rules=rules,
        photo_hashes=[f"{photo.sha256}:{photo.revision}" for photo in photos],
        notes=product.notes,
        product_code=product.product_code,
        aspect_hints=context.aspect_hints,
    )

    if not force:
        cached = find_cached_generation(db, product, input_hash)
        if cached is not None and cached.result:
            # The cached payload was enforced when it was first written, but the rules may have
            # changed since. Re-enforce on the way back onto the product (this path used to skip
            # the post-processor entirely).
            cached_result = enforce_listing_rules(
                VisionResult.model_validate(cached.result),
                rules,
                product.product_code,
                notes=product.notes,
            )
            apply_result(db, product, cached_result)
            logger.info("Reused generation %s for product %s", cached.id, product.id)
            return GenerateOutcome(
                generation=cached, product=product, cached=True, provider_calls=0
            )

    ensure_budget(db, settings)

    images = build_images(photos, paths)
    generation = AiGeneration(
        product_id=product.id,
        provider=provider.name,
        model=rendered.model or provider.default_model,
        prompt_version=rendered.prompt_version,
        photo_count=len(images),
        photo_ids=summarise_images(images),
        input_hash=input_hash,
        status=AiGenerationStatus.RUNNING,
        triggered_by=trigger,
    )
    db.add(generation)
    db.flush()

    request = VisionRequest(
        system_prompt=rendered.system_prompt,
        user_prompt=rendered.user_prompt,
        images=images,
        response_schema=rendered.response_schema,
        model=rendered.model,
        prompt_version=rendered.prompt_version,
        temperature=settings.gemini_temperature,
    )

    try:
        response = provider.generate(request)
    except VisionError as exc:
        _record_failure(db, generation, exc)
        return GenerateOutcome(
            generation=generation,
            product=product,
            cached=False,
            provider_calls=int(getattr(exc, "attempts", 1)),
        )

    result = enforce_listing_rules(
        response.result, rules, product.product_code, notes=product.notes
    )
    generation.status = AiGenerationStatus.SUCCESS
    generation.result = result.model_dump()
    generation.raw_response = (response.raw_response or "")[:RAW_RESPONSE_LIMIT]
    generation.latency_ms = response.latency_ms
    generation.input_tokens = response.input_tokens
    generation.output_tokens = response.output_tokens
    generation.model = response.model
    generation.provider = response.provider
    generation.error_code = None
    generation.error_message = None
    apply_result(db, product, result)

    logger.info(
        "Generated listing for product %s (generation %s, %s ms)",
        product.id,
        generation.id,
        response.latency_ms,
    )
    return GenerateOutcome(
        generation=generation,
        product=product,
        cached=False,
        provider_calls=response.attempts,
    )


def apply_generation(
    db: Session, product_id: int, generation_id: int
) -> tuple[Product, AiGeneration]:
    """Re-apply a stored successful generation to its product (an "undo" for edits).

    The rules are enforced again on the way through, so an old attempt can never smuggle a
    banned word past a rule the owner added afterwards.
    """
    product = get_product(db, product_id)
    generation = db.get(AiGeneration, generation_id)
    if generation is None or generation.product_id != product.id:
        raise NotFoundError(
            f"Generation {generation_id} does not belong to product {product_id}.",
            details={"product_id": product_id, "generation_id": generation_id},
        )
    if generation.status is not AiGenerationStatus.SUCCESS or not generation.result:
        raise ConflictError(
            "Only a successful generation can be applied.",
            code="AI_GENERATION_NOT_APPLICABLE",
            details={"generation_id": generation_id, "status": generation.status.value},
        )

    result = enforce_listing_rules(
        VisionResult.model_validate(generation.result),
        settings_service.seo_rules(db),
        product.product_code,
        notes=product.notes,
    )
    apply_result(db, product, result)
    logger.info("Applied generation %s to product %s", generation_id, product_id)
    return product, generation


__all__ = [
    "AiBudgetExceededError",
    "BUDGET_STATUSES",
    "GenerateOutcome",
    "MAX_JOB_PRODUCTS",
    "PromptPreview",
    "RAW_RESPONSE_LIMIT",
    "USABLE_PHOTO_STATUSES",
    "apply_generation",
    "apply_result",
    "aspect_hints_for",
    "build_context",
    "build_images",
    "calls_today",
    "compute_input_hash",
    "ensure_budget",
    "find_cached_generation",
    "generate_for_product",
    "get_product",
    "image_input",
    "list_generations",
    "preview_prompt",
    "usable_photos",
]
