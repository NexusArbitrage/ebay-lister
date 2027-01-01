"""Vision AI endpoints — Module 3 (PLAN.md §4.5).

Route layout follows the plan verbatim, which means this module owns two path prefixes:

* ``/products/{id}/generate``, ``/products/{id}/generations`` — product-scoped, because the
  effect of a generation *is* a product change (Step 5's products router will not repeat
  them);
* ``/ai/...`` — jobs, prompt preview, prompt templates and the SEO rule set, none of which
  belong to a single product.

Every endpoint commits its own transaction: a generation writes one ``ai_generations`` row
*and* the product denormalisation, and those must land together or not at all.
"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Query, status

from app.api.deps import DbSession, EbayClientDep, SettingsDep
from app.core.exceptions import ValidationAppError
from app.schemas.ai import (
    AiApplyResponse,
    AiGenerationRead,
    AiJobRead,
    AiJobRequest,
    GenerateRequest,
    GenerateResponse,
    PromptPreviewRequest,
    PromptPreviewResponse,
    PromptTemplateActivateRequest,
    PromptTemplateListResponse,
    PromptTemplateRead,
    SeoRulesResponse,
    SeoRulesUpdate,
)
from app.schemas.product import ProductRead
from app.services import ai_job_service, ai_service, prompt_service, settings_service
from app.services.vision import DEFAULT_SEO_RULES, SEO_RULES_KEY, normalise_seo_rules

router = APIRouter(tags=["ai"])


# --------------------------------------------------------------------------- #
# Per-product generation
# --------------------------------------------------------------------------- #
@router.post(
    "/products/{product_id}/generate",
    response_model=GenerateResponse,
    summary="Generate (or reuse) the listing draft for one product",
    responses={
        422: {"description": "The product has no usable photos yet"},
        429: {"description": "The daily GEMINI_DAILY_CALL_BUDGET is exhausted"},
    },
)
def generate_listing(
    product_id: int,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
    payload: GenerateRequest | None = None,
    force: bool = Query(
        False, description="Bypass the input-hash cache (same as the JSON body's force)"
    ),
    refresh_facts: bool = Query(
        False,
        description=(
            "Re-read the label and re-verify the product facts, ignoring both lookup caches "
            "(two extra provider calls)"
        ),
    ),
) -> GenerateResponse:
    """Draft the listing from the product's photos and the stored SEO rules.

    A cache hit (same photos, notes, product code, prompt version and rules) costs no model
    call and returns ``cached=true``. A provider failure is *not* an HTTP error: the
    ``ai_generations`` row is committed with ``status=ERROR`` and returned with
    ``succeeded=false``, which is the same shape the bulk job reports per product.

    A fresh generation also grounds the category via eBay Taxonomy suggestions and fills
    missing required aspects; non-fatal problems come back in ``warnings`` and the draft still
    succeeds (Session B).

    ``force`` is accepted in the query string as well as the body (PLAN.md §4.5 writes it as
    ``?force=true``), so the review page's Regenerate button can be a plain URL.

    ``refresh_facts`` is the billed escape hatch for facts that are cached but wrong: it re-reads
    the label and re-verifies the product facts (identify + grounded lookup) instead of reusing
    the cached answer. ``force`` alone never does that — it only re-rolls the prose.
    """
    product = ai_service.get_product(db, product_id)
    outcome = ai_service.generate_for_product(
        db,
        product,
        force=force or bool(payload and payload.force),
        settings=settings,
        ebay_client=client,
        refresh_facts=refresh_facts or bool(payload and payload.refresh_facts),
    )
    db.commit()
    return GenerateResponse.from_outcome(outcome)


@router.get(
    "/products/{product_id}/generations",
    response_model=list[AiGenerationRead],
    summary="Generation history for one product",
)
def list_generations(product_id: int, db: DbSession) -> list[AiGenerationRead]:
    """Every attempt, newest first — the audit trail behind the current draft."""
    return [
        AiGenerationRead.model_validate(generation)
        for generation in ai_service.list_generations(db, product_id)
    ]


@router.post(
    "/products/{product_id}/generations/{generation_id}/apply",
    response_model=AiApplyResponse,
    summary="Roll the product back to an older AI draft",
    responses={409: {"description": "That generation did not succeed"}},
)
def apply_generation(product_id: int, generation_id: int, db: DbSession) -> AiApplyResponse:
    """Re-apply a stored successful result.

    The current SEO rules are enforced again on the way through, so a rollback can never
    restore a phrase the owner has since banned.
    """
    product, generation = ai_service.apply_generation(db, product_id, generation_id)
    db.commit()
    return AiApplyResponse(
        generation=AiGenerationRead.model_validate(generation),
        product=ProductRead.model_validate(product),
    )


# --------------------------------------------------------------------------- #
# Bulk jobs
# --------------------------------------------------------------------------- #
@router.post(
    "/ai/jobs",
    response_model=AiJobRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue a bulk generation job",
    responses={
        404: {"description": "One or more product ids do not exist"},
        422: {"description": "No products, or more than MAX_JOB_PRODUCTS"},
    },
)
def create_job(payload: AiJobRequest, db: DbSession, background: BackgroundTasks) -> AiJobRead:
    """Start a background job and return its id immediately.

    Jobs are in-process: ``GET /ai/jobs/{job_id}`` is the only way to observe progress, and
    a restart forgets the list (the ``ai_generations`` rows it wrote survive).
    """
    job = ai_job_service.create_job(db, payload.product_ids, force=payload.force)
    background.add_task(ai_job_service.run_job, job.id)
    return AiJobRead.from_job(job)


@router.get("/ai/jobs", response_model=list[AiJobRead], summary="List recent AI jobs")
def list_jobs() -> list[AiJobRead]:
    """Newest first, finished jobs included until the registry prunes them."""
    return [AiJobRead.from_job(job) for job in ai_job_service.list_jobs()]


@router.get("/ai/jobs/{job_id}", response_model=AiJobRead, summary="Poll one AI job")
def get_job(job_id: str) -> AiJobRead:
    return AiJobRead.from_job(ai_job_service.get_job(job_id))


# --------------------------------------------------------------------------- #
# Prompt preview, templates and the SEO rule set
# --------------------------------------------------------------------------- #
@router.post(
    "/ai/preview-prompt",
    response_model=PromptPreviewResponse,
    summary="Render the prompt without calling the model",
    responses={422: {"description": "The product has no usable photos yet"}},
)
def preview_prompt(
    payload: PromptPreviewRequest, db: DbSession, settings: SettingsDep
) -> PromptPreviewResponse:
    """Show exactly what would be sent, so rule changes can be judged before spending quota.

    This is the Settings page's "test" button: it costs no model call and writes nothing.
    """
    product = ai_service.get_product(db, payload.product_id)
    preview = ai_service.preview_prompt(
        db,
        product,
        seo_rules=payload.seo_rules,
        notes=payload.notes,
        product_code=payload.product_code,
        settings=settings,
    )
    return PromptPreviewResponse.from_preview(product.id, preview)


@router.get(
    "/ai/prompt-templates",
    response_model=PromptTemplateListResponse,
    summary="List prompt templates",
)
def list_prompt_templates(db: DbSession) -> PromptTemplateListResponse:
    templates = prompt_service.list_templates(db)
    active = next((template for template in templates if template.is_active), None)
    return PromptTemplateListResponse(
        active_id=active.id if active else None,
        items=[PromptTemplateRead.model_validate(template) for template in templates],
    )


@router.put(
    "/ai/prompt-templates",
    response_model=PromptTemplateListResponse,
    summary="Activate a prompt template",
    responses={404: {"description": "No such template"}},
)
def activate_prompt_template(
    payload: PromptTemplateActivateRequest, db: DbSession
) -> PromptTemplateListResponse:
    """Switch the active template — the one thing the UI may change.

    Editing prompt *text* is out of scope here: a changed prompt is a new row (and a new
    ``prompt_version``), so past generations stay attributable to the text that produced them.
    """
    prompt_service.activate_template(db, payload.template_id)
    db.commit()
    return list_prompt_templates(db)


@router.get("/ai/rules", response_model=SeoRulesResponse, summary="Read the SEO rules")
def get_rules(db: DbSession) -> SeoRulesResponse:
    """The effective rule set (stored values merged over the defaults) plus the defaults."""
    return SeoRulesResponse(rules=settings_service.seo_rules(db), defaults=dict(DEFAULT_SEO_RULES))


@router.put(
    "/ai/rules",
    response_model=SeoRulesResponse,
    summary="Replace the SEO rules",
    responses={422: {"description": "Unknown rule key"}},
)
def update_rules(payload: SeoRulesUpdate, db: DbSession) -> SeoRulesResponse:
    """Persist a new rule set; it applies to the next generation, not to stored drafts.

    Unknown keys are rejected rather than dropped: a silent typo in ``banned_word`` would
    look like a working setting and quietly change nothing.
    """
    unknown = sorted(set(payload.rules) - set(DEFAULT_SEO_RULES))
    if unknown:
        raise ValidationAppError(
            "Unknown SEO rule keys.",
            code="UNKNOWN_SEO_RULES",
            details={"unknown": unknown, "allowed": sorted(DEFAULT_SEO_RULES)},
        )
    rules = normalise_seo_rules(payload.rules)
    settings_service.set_value(
        db, SEO_RULES_KEY, rules, description=settings_service.SEO_RULES_DESCRIPTION
    )
    db.commit()
    return SeoRulesResponse(rules=rules, defaults=dict(DEFAULT_SEO_RULES))
