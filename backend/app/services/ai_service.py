"""The Vision AI listing engine: photos + rules → a reviewable draft (PLAN.md §5).

Responsibilities, in the order they happen:

1. **Collect** the usable photos of a product (primary first, capped at
   ``GEMINI_MAX_IMAGES``) and the ``ai/`` copies the ingestion pipeline produced.
2. **Identify and resolve** (prompt v5): transcribe the model / FCC ID printed on the photos,
   then verify what that code identifies with a grounded web lookup. Both answers are cached
   (see :mod:`app.services.model_lookup`) and, when verified, become the *verified facts* the
   draft is written from. Every failure — no label, no match, no grounding, no budget — is a
   warning, and the draft falls back to the photos and the seller's notes.
3. **Render** the prompt from the active ``prompt_templates`` row and the live
   ``listing.seo_rules`` (see :mod:`app.services.vision.prompts`).
4. **Reuse** a previous ``SUCCESS`` generation when nothing that feeds the prompt changed —
   the SHA-256 input hash covers prompt version, rules, photo order/digests, notes, product
   code and the verified facts, so ``force`` is only needed to re-roll the creativity.
5. **Call** the provider (retries live inside the adapter) and **enforce** the rules that
   must not be left to the model.
6. **Persist** the audit trail — ``ai_generations`` keeps the raw response, latency, tokens,
   the verified facts and either the result or the error — and denormalise the accepted
   fields onto ``products``.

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
from app.models.photo import Photo
from app.models.product import Product
from app.services import (
    condition_policy,
    image_service,
    model_lookup,
    prompt_service,
    settings_service,
)
from app.services.ebay import metadata, taxonomy
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayError
from app.services.ebay.factory import get_ebay_client
from app.services.vision import (
    IDENTIFY_PROMPT_VERSION,
    AspectHint,
    ImageInput,
    ListingContext,
    ModelIdentification,
    RenderedPrompt,
    ResolvedFacts,
    VisionError,
    VisionGroundingUnsupportedError,
    VisionProvider,
    VisionRequest,
    VisionResult,
    enforce_listing_rules,
    get_vision_provider,
    render_aspect_fill_prompt,
    render_identify_prompt,
    render_lookup_prompt,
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

#: Vision prompt codes that differ from eBay's Inventory ``ConditionEnum`` spellings. The map
#: itself lives in :mod:`app.services.condition_policy`; it is re-exported here for the callers
#: that already imported it from this module.
CONDITION_ALIASES: dict[str, str] = condition_policy.CONDITION_ALIASES

#: Warning text when grounding cannot run because there are no eBay credentials.
MSG_CATEGORY_NOT_ASSIGNED_UNCONFIGURED = (
    "Category was not assigned automatically because eBay credentials are not configured."
)

#: Warning when eBay answered with zero suggestions for the title and its fallback query.
MSG_NO_CATEGORY_SUGGESTIONS = (
    "eBay returned no category suggestions for this title — pick a category manually."
)

#: Warning when every suggestion eBay returned is a parent category.
MSG_ONLY_PARENT_CATEGORIES = (
    "eBay suggested only parent categories; pick a leaf category manually."
)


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
    #: Non-fatal problems the reviewer should see (eBay unreachable, no suggestions, aux call
    #: skipped/failed ...). The generation itself still succeeded.
    warnings: tuple[str, ...] = ()

    @property
    def succeeded(self) -> bool:
        return self.generation.status is AiGenerationStatus.SUCCESS


@dataclass(frozen=True, slots=True)
class GroundingOutcome:
    """What :func:`ground_category` decided for one product."""

    #: ``True`` when a suggested leaf category was written onto the product.
    assigned: bool = False
    category_id: str | None = None
    candidates: tuple[taxonomy.CategoryCandidate, ...] = ()
    warnings: tuple[str, ...] = ()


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
    *,
    resolved_facts: ResolvedFacts | None = None,
) -> ListingContext:
    """Assemble the non-photo half of the prompt, including the category's aspect rules."""
    return ListingContext(
        sku_code=product.sku_code,
        seo_rules=seo_rules,
        notes=product.notes,
        product_code=product.product_code,
        category_name=product.category_name,
        category_hints=(product.category_name,) if product.category_name else (),
        photo_count=len(photos),
        aspect_hints=aspect_hints_for(db, product),
        resolved_facts=resolved_facts,
    )


def compute_input_hash(
    *,
    prompt_version: str,
    seo_rules: dict[str, Any],
    photo_hashes: Sequence[str],
    notes: str | None,
    product_code: str | None,
    aspect_hints: Sequence[AspectHint] = (),
    category_id: str | None = None,
    resolved_facts: ResolvedFacts | None = None,
) -> str:
    """SHA-256 over everything that can change the requested draft.

    Editing ``listing.seo_rules``, adding/reordering photos, changing the notes or the product
    code, picking a category (or its aspect list), verifying new facts for the printed code, or
    bumping ``PROMPT_VERSION`` all produce a new hash — which is what makes "regenerate"
    meaningful and the cache safe. Only the aspects' *rules* are hashed (name, required,
    selection-only, allowed values): the values eBay publishes are what change the prompt, not
    the moment they were fetched. Only the *content* of the verified facts is hashed (not the
    lookup's sources or confidence), so re-proving the same facts cannot invalidate a draft.
    """
    facts = resolved_facts.model_dump() if resolved_facts and resolved_facts.matched else None
    payload = {
        "prompt_version": prompt_version,
        "seo_rules": seo_rules,
        "photos": list(photo_hashes),
        "notes": (notes or "").strip(),
        "product_code": (product_code or "").strip(),
        "category_id": (category_id or "").strip(),
        "aspects": [hint.as_dict() for hint in aspect_hints],
        "facts": (
            {
                "product_name": facts["product_name"],
                "brand": facts["brand"],
                "generation": facts["generation"],
                "mpn": facts["mpn"],
                "matched_code": facts["matched_code"],
                "specs": facts["specs"],
            }
            if facts
            else None
        ),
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
    """Provider calls recorded since 00:00 UTC today (successes and failures).

    Counts one per generation row **plus** ``aux_provider_calls`` — every other metered call
    that generation spent: the identify pass, the grounded model lookup and the text-only
    aspect-fill call — so the daily budget stays honest without a second ``ai_generations``
    row.
    """
    start = (now or utcnow()).replace(hour=0, minute=0, second=0, microsecond=0)
    rows, aux = db.execute(
        select(
            func.count(),
            func.coalesce(func.sum(AiGeneration.aux_provider_calls), 0),
        )
        .select_from(AiGeneration)
        .where(
            AiGeneration.created_at >= start,
            AiGeneration.status.in_(BUDGET_STATUSES),
        )
    ).one()
    return int(rows or 0) + int(aux or 0)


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
# Identify → resolve pre-pass (prompt v5)
# --------------------------------------------------------------------------- #
def _budget_headroom(db: Session, settings: Settings, *, already_spent: int) -> bool:
    """Whether the pre-pass may spend one more call and still leave one for the draft.

    The draft is what the operator asked for, so the pre-pass is always the thing that gives
    way: with ``GEMINI_DAILY_CALL_BUDGET=1`` nothing is identified and the draft still runs on
    the day's only call.
    """
    budget = settings.gemini_daily_call_budget
    if budget <= 0:
        return True
    return calls_today(db) + already_spent + 2 <= budget


def _identify_codes(
    db: Session,
    product: Product,
    *,
    digest: str,
    images: Sequence[ImageInput],
    provider: VisionProvider,
    settings: Settings,
    warnings: list[str],
    refresh: bool = False,
) -> tuple[ModelIdentification | None, int]:
    """The identify pass: what model/part/regulator codes are printed on the photos?

    Cached per ``(product, photo digest, prompt version)``, so a forced re-roll or a new note
    re-drafts without paying for the same photo read again. ``refresh`` ignores that cache and
    reads the photos again (the reviewer asked for the label to be re-read). Returns
    ``(identification, calls)``.
    """
    if not refresh:
        cached = model_lookup.find_cached_identification(
            db, product_id=product.id, digest=digest, prompt_version=IDENTIFY_PROMPT_VERSION
        )
        if cached is not None:
            return cached, 0
    if not _budget_headroom(db, settings, already_spent=0):
        warnings.append(model_lookup.MSG_LOOKUP_BUDGET)
        return None, 0

    prompt = render_identify_prompt(
        sku_code=product.sku_code, photo_count=len(images), notes=product.notes
    )
    request = VisionRequest(
        system_prompt=prompt.system_prompt,
        user_prompt=prompt.user_prompt,
        images=tuple(images),
        response_schema=prompt.response_schema,
        prompt_version=prompt.prompt_version,
        temperature=settings.gemini_temperature,
    )
    try:
        response = provider.identify(request)
    except VisionError as exc:
        logger.warning("Identify pass failed for product %s: %s", product.id, exc)
        warnings.append(model_lookup.MSG_IDENTIFY_FAILED.format(error=exc))
        return None, int(exc.attempts)

    model_lookup.store_identification(
        db,
        product_id=product.id,
        digest=digest,
        prompt_version=prompt.prompt_version,
        identification=response.result,
    )
    return response.result, int(response.attempts)


def _resolve_lookup(
    db: Session,
    product: Product,
    *,
    identification: ModelIdentification,
    spent: int,
    provider: VisionProvider,
    settings: Settings,
    warnings: list[str],
    refresh: bool = False,
) -> tuple[ResolvedFacts | None, int]:
    """The grounded lookup: verify what the printed code identifies.

    Nothing enters the draft unverified: a cached positive row is reused, a fresh answer must
    pass :func:`app.services.model_lookup.validate_facts`, and every other outcome (no match,
    rejected, unsupported, transport failure, no budget) becomes a warning with no facts. Only a
    genuine no-match is cached (as a negative row for ``ttl_days``); a guardrail rejection is
    logged and warned about but never cached, because it indicts the transcript, not the product.

    ``refresh`` skips the lookup cache entirely: the reviewer asked for the label and its facts
    to be re-verified, which is the only way to replace a row that is cached but wrong.
    """
    codes = model_lookup.candidate_codes(identification)
    if not codes:
        warnings.append(model_lookup.MSG_NO_PRINTED_CODE)
        return None, spent

    brand = identification.brand or product.brand
    hit = (
        None
        if refresh
        else model_lookup.find_cached_lookup(
            db,
            brand=brand,
            codes=codes,
            identification=identification,
            min_confidence=settings.gemini_lookup_min_confidence,
        )
    )
    if hit is not None:
        if hit.facts is not None:
            logger.info(
                "Reused the verified model facts for product %s (%s%s)",
                product.id,
                hit.facts.matched_code,
                ", partial label" if hit.partial else "",
            )
            if hit.partial:
                # The facts are real but were verified for a *fuller* label: the pack may still
                # be misdescribed, so the reviewer is told where the facts came from.
                warnings.append(
                    model_lookup.MSG_PARTIAL_LOOKUP.format(
                        code=codes[0],
                        codes=", ".join(codes),
                        stored=", ".join(sorted(model_lookup.code_keys(hit.row.codes or ()))),
                    )
                )
            return hit.facts, spent
        warnings.append(model_lookup.MSG_LOOKUP_UNMATCHED.format(code=codes[0]))
        logger.warning(
            "Model lookup for product %s reused the cached no-match for %s (row %s, expires %s)",
            product.id,
            list(codes),
            hit.row.id,
            hit.row.expires_at,
        )
        return None, spent

    if not _budget_headroom(db, settings, already_spent=spent):
        warnings.append(model_lookup.MSG_LOOKUP_SKIPPED_BUDGET)
        return None, spent

    prompt = render_lookup_prompt(
        brand=brand,
        codes=codes,
        product_type=identification.product_type,
        items=identification.items,
    )
    request = VisionRequest(
        system_prompt=prompt.system_prompt,
        user_prompt=prompt.user_prompt,
        images=(),
        response_schema=prompt.response_schema,
        prompt_version=prompt.prompt_version,
        temperature=settings.gemini_temperature,
    )
    try:
        response = provider.lookup(request)
    except VisionGroundingUnsupportedError as exc:
        logger.warning("Grounded lookup unavailable for product %s: %s", product.id, exc)
        warnings.append(model_lookup.MSG_LOOKUP_UNSUPPORTED.format(model=provider.default_model))
        return None, spent + int(exc.attempts)
    except VisionError as exc:
        logger.warning("Grounded lookup failed for product %s: %s", product.id, exc)
        warnings.append(model_lookup.MSG_LOOKUP_FAILED.format(error=exc))
        return None, spent + int(exc.attempts)

    spent += int(response.attempts)
    facts = response.result
    if not response.grounded:
        # An ungrounded answer is exactly the guess the guardrail exists to stop: keep nothing.
        warnings.append(model_lookup.MSG_LOOKUP_UNSUPPORTED.format(model=response.model))
        return None, spent

    ttl_days = settings.gemini_lookup_no_match_ttl_days
    reason = model_lookup.validate_facts(
        facts,
        candidates=codes,
        brand=brand,
        min_confidence=settings.gemini_lookup_min_confidence,
        identification=identification,
    )
    if reason is not None:
        if facts.matched:
            # The lookup *did* answer, and the guardrail refused the answer: the transcript is
            # what is wrong (a misread code, a code the label never showed), not the product.
            # Warn and leave the code set uncached, so the next read of the label — and the next
            # re-run — can still verify it instead of being refused for a month by a negative row.
            logger.warning(
                "Model lookup for product %s was rejected: %s (codes=%s, matched_code=%s)",
                product.id,
                reason,
                list(codes),
                facts.matched_code,
            )
            warnings.append(model_lookup.MSG_LOOKUP_REJECTED.format(code=codes[0], reason=reason))
        else:
            # A genuine "nothing published matches this code": remember it (with the TTL) so the
            # same search is not paid for again, and tell the reviewer why the code is not a fact.
            model_lookup.store_lookup(
                db,
                brand=brand,
                codes=codes,
                facts=facts,
                ttl_days=ttl_days,
                identification=identification,
            )
            logger.warning(
                "Model lookup for product %s found no published match for %s",
                product.id,
                list(codes),
            )
            warnings.append(model_lookup.MSG_LOOKUP_UNMATCHED.format(code=codes[0]))
        return None, spent

    verified = facts.model_copy(update={"queried_codes": list(codes)})
    model_lookup.store_lookup(
        db,
        brand=brand,
        codes=codes,
        facts=verified,
        ttl_days=ttl_days,
        identification=identification,
    )
    logger.info(
        "Verified %s as %s for product %s (%s source(s))",
        verified.matched_code,
        verified.product_name,
        product.id,
        len(verified.sources),
    )
    return verified, spent


def resolve_model_facts(
    db: Session,
    product: Product,
    *,
    photos: Sequence[Photo],
    images: Sequence[ImageInput],
    provider: VisionProvider,
    settings: Settings,
    warnings: list[str],
    refresh: bool = False,
) -> tuple[ResolvedFacts | None, int]:
    """Identify the printed codes on the photos, then verify them with a grounded lookup.

    Returns ``(facts, provider_calls)``. ``facts`` is ``None`` whenever nothing was verified —
    the feature is off, no label was read, no published source matched, the answer failed the
    guardrail, the model cannot ground, or the budget had no room — and a warning says which.
    ``provider_calls`` counts every metered call the pre-pass spent, so the caller can record
    it on the generation row and keep ``calls_today`` honest.

    ``refresh`` re-reads the label and re-verifies the facts, ignoring both caches: two paid
    calls that replace whatever was cached (including a row that is cached but wrong).
    """
    if not settings.gemini_model_lookup_enabled:
        return None, 0
    digest = model_lookup.photo_digest([f"{photo.sha256}:{photo.revision}" for photo in photos])
    identification, spent = _identify_codes(
        db,
        product,
        digest=digest,
        images=images,
        provider=provider,
        settings=settings,
        warnings=warnings,
        refresh=refresh,
    )
    if identification is None:
        return None, spent
    return _resolve_lookup(
        db,
        product,
        identification=identification,
        spent=spent,
        provider=provider,
        settings=settings,
        warnings=warnings,
        refresh=refresh,
    )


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
    it is saved. The verified facts block shows the newest facts already recorded for the
    product (no lookup is made here).
    """
    settings = settings or get_settings()
    rules = settings_service.seo_rules(db) if seo_rules is None else seo_rules
    photos = usable_photos(db, product, settings)
    context = build_context(
        db, product, photos, rules, resolved_facts=model_lookup.latest_facts(db, product.id)
    )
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
def apply_result(
    db: Session,
    product: Product,
    result: VisionResult,
    *,
    condition_code: str | None = None,
) -> None:
    """Copy an accepted :class:`VisionResult` onto the product row.

    Copy fields are overwritten (the draft *is* the model's text). **Taxonomy is never
    overwritten here**: the category is owned by :func:`ground_category` (AI) or by the human
    edit endpoints, so a cached/rolled-back generation cannot clobber a manual pick. The only
    category write is a name hint for a still-category-less draft. The condition is set only
    when the owner has not chosen one yet — a human decision always wins — and when it is set
    the grade comes from :func:`condition_policy.choose_condition` (notes first, plain Used
    otherwise), never straight from the model's suggestion.
    """
    product.title = result.title
    product.description = result.description
    product.brand = result.brand
    product.item_specifics = dict(result.item_specifics)

    if not (product.category_id or "").strip() and result.category_suggestion:
        product.category_name = result.category_suggestion

    # eBay only accepts its own spelling for a selection-only aspect. Canonicalising here means a
    # model that answers "nike" still produces an approvable draft — but an off-list value is
    # kept as written, because ``approval_service`` is what must show the reviewer the problem.
    constraints = taxonomy.constraints_for(db, product.category_id or "")
    if constraints:
        product.item_specifics = taxonomy.canonicalise_specifics(
            constraints, product.item_specifics
        )

    if not (product.condition_code or "").strip():
        if condition_code is not None:
            product.condition_code = condition_code
        else:
            # The cache-reuse and re-apply paths never reconciled a category, so the policy
            # decides here too: notes first, then the model's used grade, then plain Used.
            product.condition_code = condition_policy.choose_condition(
                product.notes,
                result.suggested_condition_code,
                default_code=get_settings().ebay_default_condition,
            ).code

    product.ai_generated_at = utcnow()
    db.flush()


# --------------------------------------------------------------------------- #
# Category grounding + same-run aspect/condition auto-fill (Session B)
# --------------------------------------------------------------------------- #
def category_is_auto_assignable(product: Product, *, force: bool = False) -> bool:
    """Whether grounding may write ``product.category_id``.

    A blank category is always fillable. A non-empty one is only re-rolled when it was the
    AI's own pick (``category_source == "ai"``) **and** the caller asked for ``force`` — a
    manual pick and every pre-0010 row (``category_source IS NULL``) are preserved.
    """
    if not (product.category_id or "").strip():
        return True
    return (product.category_source or "").strip().lower() == "ai" and force


def ground_category(
    db: Session,
    product: Product,
    *,
    title: str,
    ebay_client: EbayClient | None,
    settings: Settings,
    force: bool = False,
) -> GroundingOutcome:
    """Pick the leaf category from eBay Taxonomy's suggestions for this draft's title.

    One ``getCategorySuggestions`` call (cached per query for 30 days) — with one shorter
    fallback query when the full title returns nothing. The top-ranked **selectable leaf** per
    the cached ``ebay_categories`` tree becomes ``products.category_id`` with
    ``category_source="ai"``; the 3–5 suggestions are stored on ``products.category_candidates``
    for the review UI's chips. Every failure is a warning, never an exception: the draft still
    succeeds and the reviewer picks a category by hand.
    """
    if not category_is_auto_assignable(product, force=force):
        return GroundingOutcome(category_id=(product.category_id or "").strip() or None)

    queries = taxonomy.suggestion_queries(title)
    if not queries:
        return GroundingOutcome()
    if ebay_client is None:
        return GroundingOutcome(warnings=(MSG_CATEGORY_NOT_ASSIGNED_UNCONFIGURED,))

    warnings: list[str] = []
    try:
        tree_id = taxonomy.resolve_tree_id(db, ebay_client, settings=settings)
        raw: list[dict[str, Any]] = []
        source = "ebay_suggestions"
        for index, query in enumerate(queries):
            raw = taxonomy.suggest_categories(
                db, ebay_client, query, tree_id=tree_id, settings=settings
            )
            if raw:
                source = "ebay_suggestions" if index == 0 else "ebay_suggestions_fallback"
                break
    except EbayError as exc:
        logger.warning("Category suggestions failed for product %s: %s", product.id, exc)
        warnings.append(
            f"Category suggestions are unavailable ({exc}). Pick a category manually."
        )
        return GroundingOutcome(warnings=tuple(warnings))

    if not raw:
        product.category_candidates = []
        warnings.append(MSG_NO_CATEGORY_SUGGESTIONS)
        return GroundingOutcome(warnings=tuple(warnings))

    candidates = taxonomy.resolve_suggestions(
        db, raw, tree_id=tree_id, source=source, warnings=warnings
    )
    product.category_candidates = [candidate.as_dict() for candidate in candidates]
    picked = taxonomy.pick_candidate(candidates)
    if picked is None:
        warnings.append(MSG_ONLY_PARENT_CATEGORIES)
        return GroundingOutcome(candidates=tuple(candidates), warnings=tuple(warnings))

    product.category_id = picked.category_id
    product.category_name = picked.category_name
    product.category_path = picked.category_path
    product.category_source = "ai"
    logger.info(
        "Grounded product %s category %s (%s) via %s",
        product.id,
        picked.category_id,
        picked.category_name,
        source,
    )
    return GroundingOutcome(
        assigned=True,
        category_id=picked.category_id,
        candidates=tuple(candidates),
        warnings=tuple(warnings),
    )


def reconcile_condition(
    requested: str | None,
    options: Sequence[metadata.ConditionOption],
    *,
    category_id: str = "",
) -> tuple[str | None, bool]:
    """Map a condition code onto the leaf category's allowed grades → ``(code, changed)``.

    An empty option list (unwarmed cache / eBay unreachable) returns the code untouched. A
    code the category publishes keeps its spelling; anything else falls back to a used grade
    before it ever falls back to ``options[0]`` — see
    :func:`condition_policy.reconcile_order`, which owns the order (plain "Used" first, then
    the granular used grades, then for-parts, and New only when the category publishes nothing
    else). ``category_id`` is kept for the callers' diagnostics; it plays no part in the choice.
    Never raises: the publish path's ``resolve_condition`` remains the hard gate.
    """
    return condition_policy.reconcile_order(requested, options)


def _condition_options_for(
    category_id: str,
    *,
    db: Session,
    ebay_client: EbayClient | None,
    settings: Settings,
    warnings: list[str],
) -> list[metadata.ConditionOption]:
    """The category's allowed grades (cached by :mod:`metadata`, ≤ 1 call, non-fatal)."""
    if not category_id:
        return []
    if ebay_client is not None and settings.ebay_configured:
        try:
            return metadata.get_item_conditions(
                ebay_client, category_id, settings=settings, db=db
            )
        except (EbayError, ValidationAppError) as exc:
            warnings.append(
                f"eBay's condition list for category {category_id} is unavailable ({exc}); "
                "keeping the suggested condition."
            )
            return []
    cached = metadata.load_conditions(db, settings.ebay_marketplace_id, category_id)
    if cached is None:
        cached = metadata.cached_conditions(settings.ebay_marketplace_id, category_id)
    return list(cached) if cached else []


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
def _ensure_aspects_cached(
    db: Session,
    category_id: str,
    *,
    ebay_client: EbayClient | None,
    settings: Settings,
    warnings: list[str],
) -> None:
    """Fetch a category's aspects once on demand (non-fatal: the draft stays usable)."""
    if not category_id or ebay_client is None or not settings.ebay_configured:
        return
    if taxonomy.get_cached_aspects(db, category_id):
        return
    try:
        tree_id = taxonomy.resolve_tree_id(db, ebay_client, settings=settings)
        taxonomy.sync_category_aspects(
            db, ebay_client, [category_id], tree_id=tree_id, settings=settings
        )
        db.flush()
    except (EbayError, ValidationAppError) as exc:
        logger.warning("Aspect sync failed for category %s: %s", category_id, exc)
        warnings.append(
            f"eBay's item specifics for category {category_id} could not be fetched ({exc}); "
            "required aspects were not checked."
        )


def _aspect_hints(constraints: Sequence[taxonomy.AspectConstraint]) -> tuple[AspectHint, ...]:
    """Constraints → the prompt's bounded aspect hints (same shape as ``aspect_hints_for``)."""
    return tuple(
        AspectHint(
            name=constraint.name,
            is_required=constraint.is_required,
            selection_only=constraint.selection_only,
            allowed_values=constraint.allowed_values,
        )
        for constraint in constraints
    )


def fill_missing_aspects(
    db: Session,
    product: Product,
    *,
    result: VisionResult,
    specifics: dict[str, str],
    constraints: Sequence[taxonomy.AspectConstraint],
    generation: AiGeneration,
    provider: VisionProvider,
    settings: Settings,
    warnings: list[str],
    resolved_facts: ResolvedFacts | None = None,
) -> dict[str, str]:
    """One small text-only provider call for the category's still-missing required aspects.

    Triggered only when at least one **required** aspect has no answer; the prompt asks for
    every missing aspect (required first) and only those keys are merged back, with
    selection-only values canonicalised to eBay's spelling. The verified facts (when the
    grounded lookup produced any) travel with the request, so a missing ``MPN`` is answered
    from the source rather than guessed. Budget exhaustion or a provider failure degrades to
    the deterministic path (``specifics`` unchanged) with a warning — the generation still
    succeeds. The call is recorded on ``generation.aux_provider_calls`` so ``calls_today``
    counts it.
    """
    if not constraints:
        return specifics
    extras = {
        "Brand": product.brand or result.brand or "",
        "MPN": product.product_code or "",
    }
    missing = taxonomy.missing_aspects(constraints, specifics, extra_aspects=extras)
    if not any(aspect.is_required for aspect in missing):
        return specifics

    # Persist the SUCCESS status first: ``ensure_budget`` counts today's finished rows, so the
    # main call itself must be visible before the secondary call asks for headroom.
    db.flush()
    try:
        ensure_budget(db, settings)
    except AiBudgetExceededError:
        warnings.append("Aspect auto-fill was skipped: today's AI call budget is exhausted.")
        return specifics

    prompt = render_aspect_fill_prompt(
        title=result.title,
        description=result.description,
        brand=result.brand or product.brand,
        product_code=product.product_code,
        item_specifics=specifics,
        aspect_hints=_aspect_hints(missing),
        resolved_facts=resolved_facts,
    )
    request = VisionRequest(
        system_prompt=prompt.system_prompt,
        user_prompt=prompt.user_prompt,
        images=(),
        response_schema=prompt.response_schema,
        prompt_version=prompt.prompt_version,
        temperature=settings.gemini_temperature,
    )
    try:
        response = provider.generate_aspects(request)
    except VisionError as exc:
        # ``attempts`` counts every metered call the provider made, retries included.
        generation.aux_provider_calls = int(generation.aux_provider_calls or 0) + int(exc.attempts)
        db.flush()
        warnings.append(
            f"Aspect auto-fill failed ({exc}); required item specifics may still be missing."
        )
        return specifics

    generation.aux_provider_calls = int(generation.aux_provider_calls or 0) + int(
        response.attempts
    )
    db.flush()

    # The model is asked for eBay's exact aspect names, but it sometimes answers the other
    # spelling of the same fact (``MPN`` for a category that asks for ``Manufacturer Part
    # Number``). Both resolve to the aspect we asked about, and the value is stored under that
    # aspect's own name so the gate and the payload see the name the category publishes.
    by_name: dict[str, taxonomy.AspectConstraint] = {}
    for requested in missing:
        for alias in taxonomy.aspect_alias_names(requested.name):
            by_name.setdefault(alias, requested)
    merged = dict(specifics)
    for raw_name, raw_value in response.result.item_specifics.items():
        aspect = by_name.get(str(raw_name).strip().lower())
        if aspect is None:
            continue
        value = str(raw_value).strip()
        if not value:
            continue
        if aspect.selection_only:
            canonical = taxonomy.canonical_value(aspect, value)
            if canonical is None:
                continue
            value = canonical
        merged[aspect.name] = value
    return merged


def generate_for_product(
    db: Session,
    product: Product,
    *,
    force: bool = False,
    provider: VisionProvider | None = None,
    settings: Settings | None = None,
    paths: DataPaths | None = None,
    trigger: AiTrigger = AiTrigger.MANUAL,
    ebay_client: EbayClient | None = None,
    refresh_facts: bool = False,
) -> GenerateOutcome:
    """Draft (or re-draft) the listing for one product.

    Returns an outcome instead of raising on provider failure: the ``ai_generations`` row is
    the record of what happened, and the caller decides the HTTP status from
    ``outcome.succeeded``. Expected *caller* problems (unknown product, no photos, budget)
    still raise, because nothing should be written in those cases.

    A fresh generation also runs the Session B grounding pass: eBay Taxonomy suggestions →
    leaf category (manual picks and pre-0010 rows are preserved), on-demand aspects + condition
    reconciliation, and one text-only aspect-fill call for missing required aspects (degrading
    cleanly to a warning when eBay or the provider fails). A cache hit spends no eBay or aux
    provider call and never touches the category.

    ``refresh_facts`` re-reads the label and re-verifies the product facts (two paid pre-pass
    calls, both caches ignored), so a reviewer can replace facts that are cached but wrong. It
    is separate from ``force``, which only re-rolls the prose from the facts already cached.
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
    images = build_images(photos, paths)
    warnings: list[str] = []

    # The identify → resolve pre-pass (prompt v5). Both stages are cached and self-limit against
    # today's budget, so this costs nothing on a repeat and never spends the draft's last call.
    facts, pre_calls = resolve_model_facts(
        db,
        product,
        photos=photos,
        images=images,
        provider=provider,
        settings=settings,
        warnings=warnings,
        refresh=refresh_facts,
    )

    context = build_context(db, product, photos, rules, resolved_facts=facts)
    rendered = render_prompt(prompt_service.active_template(db), context)
    input_hash = compute_input_hash(
        prompt_version=rendered.prompt_version,
        seo_rules=rules,
        photo_hashes=[f"{photo.sha256}:{photo.revision}" for photo in photos],
        notes=product.notes,
        product_code=product.product_code,
        aspect_hints=context.aspect_hints,
        category_id=product.category_id,
        resolved_facts=facts,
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
                category_name=product.category_name,
            )
            apply_result(db, product, cached_result)
            if pre_calls:
                # The draft was free but the pre-pass was not (one of the two caches missed):
                # charge the calls to the row so today's spend stays honest.
                cached.aux_provider_calls = int(cached.aux_provider_calls or 0) + pre_calls
                db.flush()
            logger.info("Reused generation %s for product %s", cached.id, product.id)
            return GenerateOutcome(
                generation=cached,
                product=product,
                cached=True,
                provider_calls=pre_calls,
                warnings=tuple(warnings),
            )

    ensure_budget(db, settings)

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
        # The pre-pass calls are recorded on the row (never a second ``ai_generations`` row) so
        # ``calls_today`` counts them; ``fill_missing_aspects`` adds its own call on top.
        aux_provider_calls=pre_calls,
        resolved_facts=facts.model_dump() if facts is not None else None,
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

    # One call: the provider's retry/backoff/fallback loop lives in
    # ``app.services.vision.base.run_with_resilience`` (so a retry reuses *this* prompt and
    # schema). ``response.attempts`` / ``exc.attempts`` is the metered call count across every
    # attempt and every model, which is what the budget and provider_calls report.
    try:
        response = provider.generate(request)
    except VisionError as exc:
        _record_failure(db, generation, exc)
        return GenerateOutcome(
            generation=generation,
            product=product,
            cached=False,
            # The pre-pass calls were spent even though the draft failed; ``aux_provider_calls``
            # already carries them, so report the honest total.
            provider_calls=pre_calls + int(exc.attempts),
            warnings=tuple(warnings),
        )

    result = enforce_listing_rules(
        response.result,
        rules,
        product.product_code,
        notes=product.notes,
        category_name=product.category_name,
    )
    generation.status = AiGenerationStatus.SUCCESS
    generation.raw_response = (response.raw_response or "")[:RAW_RESPONSE_LIMIT]
    generation.latency_ms = response.latency_ms
    generation.input_tokens = response.input_tokens
    generation.output_tokens = response.output_tokens
    generation.model = response.model
    generation.provider = response.provider
    generation.error_code = None
    generation.error_message = None

    client = ebay_client
    if client is None and settings.ebay_configured:
        client = get_ebay_client(settings)

    grounding = ground_category(
        db, product, title=result.title, ebay_client=client, settings=settings, force=force
    )
    warnings.extend(grounding.warnings)

    category_id = (product.category_id or "").strip()
    if category_id:
        _ensure_aspects_cached(
            db, category_id, ebay_client=client, settings=settings, warnings=warnings
        )
    constraints = taxonomy.constraints_for(db, category_id)
    specifics = dict(result.item_specifics)
    if grounding.assigned:
        # Decision 5: a category change narrows the draft's aspects to the new leaf's known
        # list (plus Brand/MPN), so unrelated aspects from a blind first draft are dropped.
        specifics = taxonomy.filter_specifics_to_category(constraints, specifics)
    if constraints:
        specifics = taxonomy.canonicalise_specifics(constraints, specifics)

    condition_code: str | None = None
    if not (product.condition_code or "").strip():
        # The condition is policy, not a suggestion: the seller's notes are the only source that
        # can say New, everything else lands on plain Used (see ``condition_policy``).
        decision = condition_policy.choose_condition(
            product.notes,
            result.suggested_condition_code,
            default_code=settings.ebay_default_condition,
        )
        if decision.overrode_suggestion:
            warnings.append(
                f"Condition {decision.suggested} replaced by {decision.code} — {decision.reason}."
            )
        options = _condition_options_for(
            category_id, db=db, ebay_client=client, settings=settings, warnings=warnings
        )
        reconciled, changed = reconcile_condition(decision.code, options, category_id=category_id)
        if changed and reconciled:
            warnings.append(
                f"Condition {decision.code} mapped to {reconciled} — "
                f"category {category_id} accepts {metadata.describe_conditions(options)}."
            )
        condition_code = reconciled

    specifics = fill_missing_aspects(
        db,
        product,
        result=result,
        specifics=specifics,
        constraints=constraints,
        generation=generation,
        provider=provider,
        settings=settings,
        warnings=warnings,
        resolved_facts=facts,
    )
    result = result.model_copy(update={"item_specifics": specifics})
    generation.result = result.model_dump()
    apply_result(db, product, result, condition_code=condition_code)

    logger.info(
        "Generated listing for product %s (generation %s, %s ms, %s warning(s))",
        product.id,
        generation.id,
        response.latency_ms,
        len(warnings),
    )
    return GenerateOutcome(
        generation=generation,
        product=product,
        cached=False,
        provider_calls=response.attempts + int(generation.aux_provider_calls or 0),
        warnings=tuple(warnings),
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
        category_name=product.category_name,
    )
    apply_result(db, product, result)
    logger.info("Applied generation %s to product %s", generation_id, product_id)
    return product, generation


__all__ = [
    "AiBudgetExceededError",
    "BUDGET_STATUSES",
    "CONDITION_ALIASES",
    "GenerateOutcome",
    "GroundingOutcome",
    "MAX_JOB_PRODUCTS",
    "MSG_CATEGORY_NOT_ASSIGNED_UNCONFIGURED",
    "MSG_NO_CATEGORY_SUGGESTIONS",
    "MSG_ONLY_PARENT_CATEGORIES",
    "PromptPreview",
    "RAW_RESPONSE_LIMIT",
    "USABLE_PHOTO_STATUSES",
    "apply_generation",
    "apply_result",
    "aspect_hints_for",
    "build_context",
    "build_images",
    "calls_today",
    "category_is_auto_assignable",
    "compute_input_hash",
    "ensure_budget",
    "fill_missing_aspects",
    "find_cached_generation",
    "generate_for_product",
    "get_product",
    "ground_category",
    "image_input",
    "list_generations",
    "preview_prompt",
    "reconcile_condition",
    "resolve_model_facts",
    "usable_photos",
]
